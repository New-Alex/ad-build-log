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
from process_tree import spawn_in_job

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
    return {"name": name, "exe": str(exe), "argv": [str(exe), *args], "timeout": timeout,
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
    def __init__(self):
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
    kind = event.get("type")
    if kind == "thread.started":
        state.thread_id = str(event.get("thread_id"))
        db.execute("UPDATE runs SET thread_id=? WHERE id=?", (state.thread_id, run_id))
    elif kind in ("turn.completed", "turn.failed"):
        state.finals.append(kind)
        if kind == "turn.completed" and isinstance(event.get("usage"), dict):
            state.usage = event["usage"]
        if kind == "turn.failed":
            error = event.get("error")
            state.errors.append(str(error.get("message", error)) if isinstance(error, dict) else str(error))
    elif kind == "error":
        state.errors.append(str(event.get("message", "")))
    elif kind == "item.completed" and (event.get("item") or {}).get("type") == "agent_message":
        state.messages.append(str(event["item"].get("text", "")))
    shown = describe(event)
    if shown:
        record(db, run_id, state, *shown)


class Reader:
    """Incrementally read complete JSONL lines from a growing file."""

    def __init__(self, path):
        self.path = path
        self.offset = 0
        self.buffer = b""
        self.skipping = False

    def poll(self, db, run_id, state, final=False):
        with open(self.path, "rb") as stream:
            stream.seek(self.offset)
            data = stream.read()
            self.offset += len(data)
        self.buffer += data
        while True:
            cut = self.buffer.find(b"\n")
            if cut < 0:
                break
            line, self.buffer = self.buffer[:cut], self.buffer[cut + 1:]
            if self.skipping:
                self.skipping = False
                continue
            consume_line(db, run_id, state, line)
        if len(self.buffer) > MAX_LINE and not self.skipping:
            state.protocol.append("line too long")
            record(db, run_id, state, "protocol_error",
                   f"Skipped a record longer than {MAX_LINE} bytes, reading goes on")
            self.buffer, self.skipping = b"", True
        elif self.skipping:
            self.buffer = b""
        if final and self.buffer:
            consume_line(db, run_id, state, self.buffer, complete=False)
            self.buffer = b""


def classify(state, exit_code, timed_out, stop_requested, stopped_ok):
    if stop_requested:
        return ("stopped", "Stopped by the owner · process tree stop confirmed") if stopped_ok else (
            "stop_unconfirmed", "Process tree stop not confirmed")
    if timed_out:
        suffix = "process tree stop confirmed" if stopped_ok else "stop not confirmed"
        return ("timeout" if stopped_ok else "stop_unconfirmed"), f"Time limit exceeded · {suffix}"
    if state.errors or "turn.failed" in state.finals:
        text = " | ".join(state.errors) or "turn.failed"
        if QUOTA.search(text):
            return "quota", "Quota or rate limit: " + text[:500]
        if AUTH.search(text):
            return "auth", "No access or not signed in: " + text[:500]
        return "failed", "The CLI reported an error: " + text[:500]
    if exit_code != 0:
        return "failed", f"Exit code {exit_code} with no error in the events"
    if not state.finals or state.finals[-1] != "turn.completed":
        return "incomplete", "Exit code 0 but no final turn.completed event; needs a look"
    return "completed", None


def start_run(app, task_id, executor_name="codex", note=""):
    """Validate and register a run; return the prepared tuple for execute_run."""
    task = app.task(task_id)
    with app.db:
        app.db.execute("BEGIN IMMEDIATE")
        blocker = app.tree_blocker(task["repo"])
        if blocker:
            raise ValueError(blocker["reason"] or f"Working tree busy · {blocker['kind']} {blocker['id']}")
    workdir = ensure_worktree(app, task)
    task = app.task(task_id)
    check = read_check(task)
    executor = read_executor(task["config"], executor_name, workdir)
    version = probe_version(executor)
    logs = app.database.with_name(app.database.name + ".logs")
    logs.mkdir(exist_ok=True)
    prompt = build_prompt(app, task, check, note)
    with app.db:
        app.db.execute("BEGIN IMMEDIATE")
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
    state = RunState()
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
                time.sleep(poll)
            exit_code = process.returncode
            stop_requested = app.db.execute("SELECT stop_requested FROM runs WHERE id=?",
                                            (run_id,)).fetchone()[0] is not None
            lingering = False
            try:
                lingering = job.active() > 0
            except OSError:
                lingering = True
            if timed_out:
                stopped_ok = stopped_ok and job.stop()
            elif lingering or stop_requested:
                stopped_ok = job.stop()
            else:
                stopped_ok = True
            with app.db:
                reader.poll(app.db, run_id, state, final=True)
                status, reason = classify(state, exit_code, timed_out, stop_requested, stopped_ok)
                if lingering and status == "completed":
                    reason = "The executor left child processes; they were stopped"
                if state.protocol and status == "completed":
                    reason = (reason + " · " if reason else "") + f"protocol errors: {len(state.protocol)}"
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
