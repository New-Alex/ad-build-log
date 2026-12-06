"""Run a coding-agent CLI (first: Codex CLI) for a card in a panel-owned Git worktree.

The panel does not trust what the agent says. It records the CLI events, decides the
outcome from the protocol (final turn event, exit code, end of both streams) and then
runs its own trusted check on the worktree.
"""

import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

from acceptance import (Acceptance, git, now, outside_repo, read_check, read_json,
                        require_text)
from process_tree import EXIT_GRACE, spawn_in_job
from claude_stream import AUTH_ERRORS, QUOTA_ERRORS, translate

CHUNK = 64 * 1024
STOP_GRACE = 10
MAX_LINE = 1_000_000          # one JSONL record; longer lines are reported and skipped
MAX_TEXT = 4_000              # stored text per event
PROPOSAL = re.compile(r"^\s*PROPOSAL:\s*(.+)$", re.M)
QUOTA = re.compile(r"quota|rate.?limit|usage limit|too many requests|429", re.I)
AUTH = re.compile(r"unauthori[sz]ed|401|403|forbidden|not logged in|login|auth", re.I)

# Live stop handles: run id -> WindowsJob. Only valid inside the process that started the run.
JOBS = {}
JOBS_LOCK = threading.Lock()


def read_executor(config_path, name, workdir):
    raw = read_json(config_path).get("executors", {}).get(name)
    if raw is None:
        raise ValueError(f"Executor \"{name}\" is not defined in the trusted configuration")
    protocol = raw.get("protocol", "claude" if name == "claude" else "codex")
    if protocol not in ("codex", "claude"):
        raise ValueError("executors.protocol must be codex or claude")
    argv = raw["argv"]
    if not isinstance(argv, list) or not argv or any(
        not isinstance(arg, str) or "\0" in arg for arg in argv
    ):
        raise ValueError("executors.argv: a non-empty list of strings is required")
    exe = Path(sys.executable if argv[0] == "{python}" else argv[0])
    if not exe.is_absolute():
        raise ValueError("The executor must be an absolute path to an .exe or {python}")
    exe = exe.resolve(strict=True)
    if not exe.is_file() or (os.name == "nt" and exe.suffix.lower() != ".exe"):
        raise ValueError("On Windows the executor must be an .exe file, not an npm wrapper")
    timeout = raw.get("timeout", 900)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("executors.timeout: a positive number of seconds is required")
    version_args = raw.get("version_args", ["--version"])
    args = [arg.replace("{workdir}", str(workdir)) for arg in argv[1:]]
    return {"name": name, "protocol": protocol, "exe": str(exe), "argv": [str(exe), *args], "timeout": timeout,
            "version_argv": [str(exe), *version_args]}


def probe_version(executor):
    try:
        result = subprocess.run(executor["version_argv"], capture_output=True, timeout=20,
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"The executor did not answer the version check: {error}") from error
    text = (result.stdout or result.stderr).decode("utf-8", errors="replace").strip()
    if result.returncode != 0 or not text:
        raise ValueError(f"Executor version check failed (exit code {result.returncode})")
    return text.splitlines()[0][:200]


def planned_worktree(app, task):
    """Path of the card worktree, existing or the one ensure_worktree would create; no changes."""
    row = app.db.execute("SELECT path FROM worktrees WHERE task=?", (task["id"],)).fetchone()
    if row:
        return Path(row["path"])
    key = hashlib.sha256(task["id"].encode("utf-8")).hexdigest()[:10]
    return (app.database.with_name(app.database.name + ".worktrees") / f"card-{key}").resolve()


def ensure_worktree(app, task):
    """Create (once) a worktree for the card next to the database and point the card at it."""
    row = app.db.execute("SELECT * FROM worktrees WHERE task=?", (task["id"],)).fetchone()
    if row:
        path = Path(row["path"])
        top = Path(os.fsdecode(git(path, "rev-parse", "--show-toplevel").strip())).resolve()
        if top != path.resolve() or task["repo"] != str(path):
            raise ValueError("The card worktree does not match the panel record. The owner needs to check it")
        return path
    origin = Path(task["repo"])
    key = hashlib.sha256(task["id"].encode("utf-8")).hexdigest()[:10]
    root = app.database.with_name(app.database.name + ".worktrees")
    outside_repo(root, origin)
    root.mkdir(exist_ok=True)
    path = (root / f"card-{key}").resolve()
    branch = f"adbl/card-{key}"
    if path.exists():
        raise ValueError(f"The worktree folder already exists: {path}")
    git(origin, "worktree", "add", "-b", branch, str(path), task["base"])
    with app.db:
        app.db.execute("INSERT INTO worktrees VALUES (?,?,?,?,?)",
                       (task["id"], str(origin), str(path), branch, now()))
        app.db.execute("UPDATE tasks SET repo=? WHERE id=?", (str(path), task["id"]))
    return path


def build_prompt(app, task, check, note=""):
    lines = [f"Task {task['id']}: {task['goal']}", "",
             f"This Git worktree was created from revision {task['base'][:12]}.", "", "Acceptance criteria:"]
    for row in app.criteria(task["id"]):
        test = f" (test {row['test']})" if row["test"] else " (the whole test suite passes)"
        lines.append(f"- {row['id']} · {row['label']}{test}")
    lines += [
        "", "Rules:",
        "- Change only what the criteria need.",
        "- Do not change or weaken tests: the panel compares test files with the base and will ask for a manual review.",
        "- Do not commit or push, and do not change Git settings.",
        "- Do not do work outside the task. Describe it in the final message as a line \"PROPOSAL: ...\".",
        "- At the end, list briefly what you changed and how you checked it.",
        "", "The panel will check the result itself with: " + " ".join(check["argv"][1:]),
    ]
    if note and note.strip():
        lines += ["", "Note from the owner:", note.strip()]
    return "\n".join(lines) + "\n"


def describe(event):
    """Turn one Codex JSONL event into (type, short text) for the window; None to hide."""
    kind = event.get("type")
    if not isinstance(kind, str):
        return "protocol_error", "Event without a type field"
    if kind == "thread.started":
        return kind, "Session " + str(event.get("thread_id", "?"))
    if kind == "turn.started":
        return kind, "Turn started"
    if kind == "turn.completed":
        usage = event.get("usage") or {}
        if usage:
            return kind, ("Turn completed · tokens: input " + str(usage.get("input_tokens", "n/a"))
                          + " (cached " + str(usage.get("cached_input_tokens", "n/a")) + "), output "
                          + str(usage.get("output_tokens", "n/a")))
        return kind, "Turn completed · usage: n/a"
    if kind == "turn.failed":
        error = event.get("error") or {}
        return kind, "Turn failed: " + str(error.get("message", error) if isinstance(error, dict) else error)
    if kind == "error":
        return kind, "CLI error: " + str(event.get("message", ""))
    if kind.startswith("item."):
        item = event.get("item") or {}
        itype = item.get("type")
        if kind == "item.updated":
            return None
        if itype == "agent_message":
            return ("agent_message", item.get("text", "")) if kind == "item.completed" else None
        if itype == "reasoning":
            return ("reasoning", "Reasoning: " + item.get("text", "")) if kind == "item.completed" else None
        if itype == "command_execution":
            text = "Command: " + str(item.get("command", ""))
            if kind == "item.completed":
                text += f" → exit code {item.get('exit_code', '?')}"
            return "command", text
        if itype == "file_change":
            if kind != "item.completed":
                return None
            changes = ", ".join(f"{c.get('path')} ({c.get('kind')})" for c in item.get("changes", [])
                                if isinstance(c, dict))
            return "file_change", "Files changed: " + (changes or "none")
        if itype == "error":
            return "error", "Error: " + str(item.get("message", ""))
        if kind == "item.completed":
            return "item", f"{itype}: " + json.dumps(item, ensure_ascii=False)[:500]
        return None
    return "unknown", f"Unknown event {kind}"


class RunState:
    def __init__(self, protocol="codex"):
        self.protocol_name = protocol
        self.diagnostic = None
        self.final_text = None
        self.thread_id = None
        self.finals = []          # turn.completed / turn.failed in order
        self.errors = []
        self.usage = None
        self.messages = []
        self.protocol = []
        self.seq = 0


def record(db, run_id, state, kind, text):
    state.seq += 1
    db.execute("INSERT INTO run_events VALUES (?,?,?,?,?)",
               (run_id, state.seq, now(), kind, text[:MAX_TEXT]))


def consume_line(db, run_id, state, raw, complete=True):
    line = raw.rstrip(b"\r")
    if not line.strip():
        return
    try:
        event = json.loads(line.decode("utf-8"))
        if not isinstance(event, dict):
            raise ValueError("not an object")
    except (UnicodeDecodeError, ValueError) as error:
        state.protocol.append(str(error))
        what = "Truncated last record" if not complete else "Line is not JSON"
        record(db, run_id, state, "protocol_error", f"{what} ({len(line)} bytes): {error}")
        return
    if state.protocol_name == "claude":
        try:
            normalized = list(translate(event))
        except ValueError as error:
            state.protocol.append(str(error))
            record(db, run_id, state, "protocol_error", f"Malformed Claude Code event: {error}")
            return
        for message in normalized:
            consume_event(db, run_id, state, message)
    else:
        consume_event(db, run_id, state, event)


def consume_event(db, run_id, state, event):
    kind = event.get("type")
    if state.protocol_name == "claude" and kind in ("claude.diagnostic", "claude.retry"):
        if kind == "claude.diagnostic":
            state.diagnostic = event["message"]
        record(db, run_id, state, kind, event["message"])
        return
    problem = malformed(event)
    if problem:
        state.protocol.append(problem)
        record(db, run_id, state, "protocol_error", f"Malformed {kind or 'event'}: {problem}")
        return
    if kind == "thread.started":
        state.thread_id = str(event.get("thread_id"))
        db.execute("UPDATE runs SET thread_id=? WHERE id=?", (state.thread_id, run_id))
    elif kind in ("turn.completed", "turn.failed"):
        state.finals.append(kind)
        if kind == "turn.completed":
            state.usage = event["usage"]
            if state.protocol_name == "claude":
                state.final_text = event["final_text"]
        if kind == "turn.failed":
            if state.protocol_name == "claude" and isinstance(event.get("usage"), dict):
                state.usage = event["usage"]
            error = event.get("error")
            state.errors.append(str(error.get("message", error)) if isinstance(error, dict) else str(error))
    elif kind == "error":
        state.errors.append(str(event.get("message", "")))
    elif kind == "item.completed" and (event.get("item") or {}).get("type") == "agent_message":
        state.messages.append(str(event["item"].get("text", "")))
    try:
        shown = describe(event)
    except (AttributeError, TypeError, ValueError) as error:
        state.protocol.append(str(error))
        shown = ("protocol_error", f"Could not read {kind} event: {error}")
    if shown:
        record(db, run_id, state, *shown)


USAGE_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens")


def malformed(event):
    """Reason why an event breaks the 0.163 contract, or None. Malformed finals do not count."""
    kind = event.get("type")
    if kind == "turn.completed":
        usage = event.get("usage")
        if not isinstance(usage, dict):
            return "usage must be an object"
        bad = [key for key in USAGE_FIELDS if key in usage and (
            type(usage[key]) is not int or usage[key] < 0)]
        if bad or "input_tokens" not in usage or "output_tokens" not in usage:
            return "usage needs non-negative integer input_tokens and output_tokens"
    if kind == "turn.failed" and not (isinstance(event.get("error"), dict)
                                      and isinstance(event["error"].get("message"), str)):
        return "error.message must be a string"
    if isinstance(kind, str) and kind.startswith("item.") and not isinstance(event.get("item"), dict):
        return "item must be an object"
    return None


class Reader:
    """Incrementally read complete JSONL lines from a growing file."""

    def __init__(self, path):
        self.path = path
        self.offset = 0
        self.buffer = b""
        self.skipping = False

    def too_long(self, db, run_id, state):
        state.protocol.append("line too long")
        record(db, run_id, state, "protocol_error",
               f"Skipped a record longer than {MAX_LINE} bytes, reading goes on")

    def feed(self, db, run_id, state, data):
        while data:
            cut = data.find(b"\n")
            if cut < 0:
                if not self.skipping:
                    self.buffer += data
                    if len(self.buffer) > MAX_LINE:
                        self.too_long(db, run_id, state)
                        self.buffer, self.skipping = b"", True
                return
            piece, data = data[:cut], data[cut + 1:]
            if self.skipping:
                self.skipping = False
                continue
            line, self.buffer = self.buffer + piece, b""
            if len(line) > MAX_LINE:
                self.too_long(db, run_id, state)
            else:
                consume_line(db, run_id, state, line)

    def poll(self, db, run_id, state, final=False):
        with open(self.path, "rb") as stream:
            stream.seek(self.offset)
            while True:
                data = stream.read(CHUNK)
                if not data:
                    break
                self.offset += len(data)
                self.feed(db, run_id, state, data)
        if final:
            if self.buffer and not self.skipping:
                consume_line(db, run_id, state, self.buffer, complete=False)
            self.buffer, self.skipping = b"", False


def classify(state, exit_code, timed_out, stop_requested, stopped_ok):
    if stop_requested:
        return ("stopped", "Stopped by the owner · process tree stop confirmed") if stopped_ok else (
            "stop_unconfirmed", "Process tree stop not confirmed")
    if timed_out:
        suffix = "process tree stop confirmed" if stopped_ok else "stop not confirmed"
        return ("timeout" if stopped_ok else "stop_unconfirmed"), f"Time limit exceeded · {suffix}"
    diagnostic = state.diagnostic if state.protocol_name == "claude" else None
    if state.errors or "turn.failed" in state.finals or (diagnostic and exit_code != 0):
        text = " | ".join([*state.errors, *([diagnostic] if diagnostic else [])]) or "turn.failed"
        if diagnostic in QUOTA_ERRORS:
            return "quota", "Quota or request limit: " + text[:500]
        if diagnostic in AUTH_ERRORS:
            return "auth", "Access or sign-in required: " + text[:500]
        if QUOTA.search(text):
            return "quota", "Quota or rate limit: " + text[:500]
        if AUTH.search(text):
            return "auth", "No access or not signed in: " + text[:500]
        return "failed", "The CLI reported an error: " + text[:500]
    if exit_code != 0:
        return "failed", f"Exit code {exit_code} with no error in the events"
    if not state.finals or state.finals[-1] != "turn.completed":
        final = "successful result" if state.protocol_name == "claude" else "turn.completed"
        return "incomplete", f"Exit code 0 but no final {final} event; needs a look"
    return "completed", None


def start_run(app, task_id, executor_name="codex", note=""):
    """Validate and register a run; return the prepared tuple for execute_run."""
    task = app.task(task_id)
    with app.db:
        app.db.execute("BEGIN IMMEDIATE")
        app.require_working_copy(task_id)
        blocker = app.tree_blocker(task["repo"])
        if blocker:
            raise ValueError(blocker["reason"] or f"Working tree busy · {blocker['kind']} {blocker['id']}")
    # Validate the request and the trusted config before Git or the card change.
    read_check(task)
    executor = read_executor(task["config"], executor_name, planned_worktree(app, task))
    version = probe_version(executor)
    workdir = ensure_worktree(app, task)
    task = app.task(task_id)
    check = read_check(task)
    logs = app.database.with_name(app.database.name + ".logs")
    logs.mkdir(exist_ok=True)
    prompt = build_prompt(app, task, check, note)
    with app.db:
        app.db.execute("BEGIN IMMEDIATE")
        app.require_working_copy(task_id)
        blocker = app.tree_blocker(task["repo"])
        if blocker:
            raise ValueError(blocker["reason"] or "Working tree busy")
        run_id = app.db.execute("""
            INSERT INTO runs(task,executor,started,status,argv,cwd,exe,version,prompt,owner_pid)
            VALUES (?,?,?,'running',?,?,?,?,?,?)""", (
            task_id, executor_name, now(), json.dumps(executor["argv"], ensure_ascii=False),
            str(workdir), executor["exe"], version, prompt, os.getpid(),
        )).lastrowid
        paths = {name: logs / f"run{run_id}.{name}" for name in ("stdout.log", "stderr.log", "prompt.txt")}
        app.db.execute("UPDATE runs SET stdout=?,stderr=? WHERE id=?",
                       (str(paths["stdout.log"]), str(paths["stderr.log"]), run_id))
    paths["prompt.txt"].write_text(prompt, encoding="utf-8")
    return run_id, task_id, executor, workdir, paths


def stop_run(app, run_id):
    with app.db:
        changed = app.db.execute(
            "UPDATE runs SET stop_requested=? WHERE id=? AND status='running' AND stop_requested IS NULL",
            (now(), run_id)).rowcount
    if not changed:
        raise ValueError("The run has already finished or a stop was already requested")
    with JOBS_LOCK:
        job = JOBS.get(run_id)
    if job is None:
        raise ValueError("The executor process belongs to another panel process")
    job.stop()


def execute_run(app, prepared, auto_check=True, poll=0.2):
    run_id, task_id, executor, workdir, paths = prepared
    state = RunState(executor.get("protocol", "codex"))
    timed_out = stopped_ok = False
    exit_code = None
    with paths["stdout.log"].open("xb") as out, paths["stderr.log"].open("xb") as err:
        try:
            process, job = spawn_in_job(executor["argv"], str(workdir), out, err,
                                        stdin_path=paths["prompt.txt"])
        except OSError as error:
            with app.db:
                app.db.execute("UPDATE runs SET status='launch_error',reason=?,finished=? WHERE id=?",
                               (str(error), now(), run_id))
            return run_id
        with JOBS_LOCK:
            JOBS[run_id] = job
        reader = Reader(paths["stdout.log"])
        deadline = time.monotonic() + executor["timeout"]
        try:
            with app.db:
                record(app.db, run_id, state, "run", "Run: " + " ".join(executor["argv"][1:]))
            while process.poll() is None:
                with app.db:
                    reader.poll(app.db, run_id, state)
                if time.monotonic() > deadline and not timed_out:
                    timed_out = True
                    stopped_ok = job.stop()
                elif timed_out and time.monotonic() > deadline + STOP_GRACE:
                    try:
                        process.kill()
                    except OSError:
                        pass
                    break
                time.sleep(poll)
            exit_code = process.returncode
            stop_requested = app.db.execute("SELECT stop_requested FROM runs WHERE id=?",
                                            (run_id,)).fetchone()[0] is not None
            lingering = False
            if timed_out:
                stopped_ok = stopped_ok and job.stop()
            elif stop_requested:
                stopped_ok = job.stop()
            else:
                try:
                    lingering = not job.wait_empty(EXIT_GRACE)
                except OSError:
                    lingering = True
                stopped_ok = job.stop() if lingering else True
            with app.db:
                app.db.execute("BEGIN IMMEDIATE")
                latest_stop = app.db.execute("SELECT stop_requested FROM runs WHERE id=?",
                                             (run_id,)).fetchone()[0] is not None
                if latest_stop and not stop_requested:
                    stopped_ok = job.stop()
                reader.poll(app.db, run_id, state, final=True)
                status, reason = classify(state, exit_code, timed_out, latest_stop, stopped_ok)
                if lingering and not stopped_ok and status not in ("stopped", "stop_unconfirmed", "timeout"):
                    status, reason = "stop_unconfirmed", "The executor left child processes; stop not confirmed"
                elif lingering and status == "completed":
                    status, reason = "lingering", "The executor left child processes; they were stopped"
                if state.protocol and status == "completed":
                    reason = (reason + " · " if reason else "") + f"protocol errors: {len(state.protocol)}"
                if state.protocol_name == "claude":
                    final = state.final_text if status == "completed" else None
                else:
                    final = state.messages[-1] if state.messages else None
                record(app.db, run_id, state, "result",
                       f"Result: {status}" + (f" · {reason}" if reason else ""))
                app.db.execute("""
                    UPDATE runs SET finished=?,status=?,reason=?,exit_code=?,usage=?,final_message=?
                    WHERE id=?""", (now(), status, reason, exit_code,
                                    json.dumps(state.usage, ensure_ascii=False) if state.usage else None,
                                    final, run_id))
                for title in PROPOSAL.findall(final or ""):
                    app.db.execute("INSERT INTO proposals(task,title,source) VALUES (?,?,?)",
                                   (task_id, title.strip()[:300], f"run {run_id} · final message"))
        finally:
            with JOBS_LOCK:
                JOBS.pop(run_id, None)
            job.close()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                    process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
    if auto_check and status == "completed":
        try:
            attempt = app.run(task_id)
            with app.db:
                app.db.execute("UPDATE runs SET check_attempt=? WHERE id=?", (attempt, run_id))
                record(app.db, run_id, state, "check", f"Panel check started · attempt {attempt}")
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
            with app.db:
                record(app.db, run_id, state, "check_error", f"Check not started: {error}")
    return run_id


def events(app, run_id, after=0, limit=500):
    return [dict(row) for row in app.db.execute(
        "SELECT seq,at,type,text FROM run_events WHERE run=? AND seq>? ORDER BY seq LIMIT ?",
        (run_id, after, limit))]
