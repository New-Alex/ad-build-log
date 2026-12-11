"""Read a finished coding-agent log and attach it to a card.

The panel does not start agents. The owner runs Codex CLI (`codex exec --json`), Claude Code
(`claude -p --output-format stream-json --verbose`) or a tool built on them, and attaches the
saved log to the card. The panel reads the events, the final result and the token usage.
It does not trust what the agent says: the card is accepted only by the panel's own check.
"""

import hashlib
import json
from pathlib import Path
import re

from acceptance import now, require_text
from claude_stream import AUTH_ERRORS, QUOTA_ERRORS, translate

MAX_LINE = 1_000_000          # one JSONL record; longer lines are reported and skipped
MAX_TEXT = 4_000              # stored text per event
MAX_LOG = 200_000_000         # bytes read from one log
PROPOSAL = re.compile(r"^\s*PROPOSAL:\s*(.+)$", re.M)
QUOTA = re.compile(r"quota|rate.?limit|usage limit|too many requests|429", re.I)
AUTH = re.compile(r"unauthori[sz]ed|401|403|forbidden|not logged in|login|auth", re.I)
USAGE_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens")
PROTOCOLS = ("codex", "claude")


def describe(event):
    """Turn one Codex-style event into (type, short text) for the history; None to hide."""
    kind = event.get("type")
    if not isinstance(kind, str):
        return "protocol_error", "Event without a type field"
    if kind == "thread.started":
        return kind, "Session " + str(event.get("thread_id", "?"))
    if kind == "turn.started":
        return kind, "Turn started"
    if kind == "turn.completed":
        usage = event.get("usage") or {}
        return kind, ("Turn completed · tokens: input " + str(usage.get("input_tokens", "n/a"))
                      + " (cached " + str(usage.get("cached_input_tokens", "n/a")) + "), output "
                      + str(usage.get("output_tokens", "n/a")))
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


def malformed(event):
    """Reason why an event breaks the Codex JSONL contract, or None. Malformed finals do not count."""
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


class LogState:
    def __init__(self, protocol):
        self.protocol_name = protocol
        self.diagnostic = None
        self.final_text = None
        self.thread_id = None
        self.finals = []          # turn.completed / turn.failed in order
        self.errors = []
        self.usage = None
        self.messages = []
        self.protocol = []
        self.events = []          # (type, text) for the card history

    def record(self, kind, text):
        self.events.append((kind, text[:MAX_TEXT]))


def consume_line(state, raw, complete=True):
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
        state.record("protocol_error", f"{what} ({len(line)} bytes): {error}")
        return
    if state.protocol_name == "claude":
        try:
            normalized = list(translate(event))
        except ValueError as error:
            state.protocol.append(str(error))
            state.record("protocol_error", f"Malformed Claude Code event: {error}")
            return
        for message in normalized:
            consume_event(state, message)
    else:
        consume_event(state, event)


def consume_event(state, event):
    kind = event.get("type")
    if state.protocol_name == "claude" and kind in ("claude.diagnostic", "claude.retry"):
        if kind == "claude.diagnostic":
            state.diagnostic = event["message"]
        state.record(kind, event["message"])
        return
    problem = malformed(event)
    if problem:
        state.protocol.append(problem)
        state.record("protocol_error", f"Malformed {kind or 'event'}: {problem}")
        return
    if kind == "thread.started":
        state.thread_id = str(event.get("thread_id"))
    elif kind in ("turn.completed", "turn.failed"):
        state.finals.append(kind)
        if kind == "turn.completed":
            state.usage = event["usage"]
            if state.protocol_name == "claude":
                state.final_text = event["final_text"]
                # A rejected request earlier in the session was retried and the run succeeded:
                # the diagnostic stays in the history, the outcome comes from the final result.
                state.diagnostic = None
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
        state.record(*shown)


def read_log(path, protocol, data=None):
    """Parse a whole log into a LogState. Lines longer than MAX_LINE are skipped.

    data, when given, is the already read content of the file at path.
    """
    if protocol not in PROTOCOLS:
        raise ValueError("protocol: codex or claude")
    state = LogState(protocol)
    if data is None:
        path = Path(path)
        if path.stat().st_size > MAX_LOG:
            raise ValueError(f"The log is larger than {MAX_LOG // 1_000_000} MB")
        data = path.read_bytes()
    if len(data) > MAX_LOG:
        raise ValueError(f"The log is larger than {MAX_LOG // 1_000_000} MB")
    lines = data.split(b"\n")    # records end with \n only; the last piece is unfinished or empty
    for number, raw in enumerate(lines):
        complete = number < len(lines) - 1
        if not complete and not raw:
            break
        if len(raw) > MAX_LINE:
            state.protocol.append("line too long")
            state.record("protocol_error", f"Skipped a record longer than {MAX_LINE} bytes")
            continue
        consume_line(state, raw, complete)
    return state


def classify(state):
    """Outcome of an attached log. There is no exit code: only the events count."""
    diagnostic = state.diagnostic if state.protocol_name == "claude" else None
    if state.errors or "turn.failed" in state.finals or diagnostic:
        text = " | ".join([*state.errors, *([diagnostic] if diagnostic else [])]) or "turn.failed"
        if diagnostic in QUOTA_ERRORS:
            return "quota", "Quota or request limit: " + text[:500]
        if diagnostic in AUTH_ERRORS:
            return "auth", "Access or sign-in required: " + text[:500]
        if QUOTA.search(text):
            return "quota", "Quota or rate limit: " + text[:500]
        if AUTH.search(text):
            return "auth", "No access or not signed in: " + text[:500]
        return "failed", "The agent reported an error: " + text[:500]
    if not state.finals or state.finals[-1] != "turn.completed":
        final = "successful result" if state.protocol_name == "claude" else "turn.completed"
        return "incomplete", f"The log has no final {final} event (cut off or still running)"
    if state.protocol:
        return "completed", f"Completed, {len(state.protocol)} unreadable record(s) skipped"
    return "completed", None


def _usage(text):
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def same_run(app, task_id, state, data, protocol):
    """(run id, kind) of a run of this card that the log already describes, or (None, None).

    A log is known by its bytes. kind is "same" when the card has this exact log, and "grown"
    when an incomplete run was attached from an earlier, shorter copy of it (the agent kept
    writing). The same bytes read with another protocol are "grown" too: the owner corrected
    a wrong format choice, so the run is read again. Two different logs are two runs, even from one agent session with equal usage.
    A run recorded by the old built-in executor has no stored log hash: it matches by the
    agent thread and the usage.
    """
    digest = hashlib.sha256(data).hexdigest()
    for row in app.db.execute("""
            SELECT id,status,usage,thread_id,argv,log_sha256,log_size,log_protocol FROM runs
            WHERE task=? ORDER BY id DESC""", (task_id,)):
        if row["log_sha256"]:
            if row["log_sha256"] == digest:
                return row["id"], "same" if row["log_protocol"] == protocol else "grown"
            size = row["log_size"] or 0
            if (row["status"] == "incomplete" and size < len(data)
                    and hashlib.sha256(data[:size]).hexdigest() == row["log_sha256"]):
                return row["id"], "grown"
        elif (row["argv"] != "[]" and state.thread_id and row["thread_id"] == state.thread_id
              and _usage(row["usage"]) == state.usage):
            return row["id"], "same"
    return None, None


def attach(app, task_id, path, protocol, executor=None):
    """Store an agent log as a run of the card. Returns the run id.

    Attaching the same log again does not count it twice, and a log attached while the agent
    was still writing it is updated in place when the longer log is attached.
    """
    task = app.task(task_id)
    path = Path(require_text(str(path), "log")).resolve(strict=True)
    if not path.is_file():
        raise ValueError("The log must be a file")
    if path.stat().st_size > MAX_LOG:
        raise ValueError(f"The log is larger than {MAX_LOG // 1_000_000} MB")
    data = path.read_bytes()      # one read: the agent may still be appending to the file
    state = read_log(path, protocol, data)
    status, reason = classify(state)
    if protocol == "claude":
        final = state.final_text if status == "completed" else None
    else:
        final = state.messages[-1] if state.messages else None
    state.record("result", f"Result: {status}" + (f" · {reason}" if reason else ""))
    name = executor or protocol
    usage = json.dumps(state.usage) if state.usage else None
    digest = hashlib.sha256(data).hexdigest()
    with app.db:
        app.db.execute("BEGIN IMMEDIATE")
        run_id, match = same_run(app, task["id"], state, data, protocol)
        if match == "same":
            return run_id
        if match == "grown":
            app.db.execute("""
                UPDATE runs SET executor=?,finished=?,status=?,reason=?,exe=?,thread_id=?,usage=?,
                                final_message=?,stdout=?,log_sha256=?,log_size=?,log_protocol=?
                WHERE id=?
                """, (name, now(), status, reason, str(path), state.thread_id, usage, final, str(path),
                      digest, len(data), protocol, run_id))
            app.db.execute("DELETE FROM run_events WHERE run=?", (run_id,))
            app.db.execute("DELETE FROM proposals WHERE task=? AND source=?",
                           (task["id"], f"agent log {run_id}"))
        else:
            run_id = app.db.execute("""
                INSERT INTO runs(task,executor,started,finished,status,reason,argv,cwd,exe,thread_id,
                                 usage,final_message,stdout,prompt,log_sha256,log_size,log_protocol)
                VALUES (?,?,?,?,?,?,'[]','',?,?,?,?,?,'',?,?,?)
                """, (task["id"], name, now(), now(), status, reason, str(path), state.thread_id,
                      usage, final, str(path), digest, len(data), protocol)).lastrowid
        app.db.executemany("INSERT INTO run_events VALUES (?,?,?,?,?)",
                           ((run_id, seq, now(), kind, text)
                            for seq, (kind, text) in enumerate(state.events, 1)))
        for title in PROPOSAL.findall(final or ""):
            app.db.execute("INSERT INTO proposals(task,title,source) VALUES (?,?,?)",
                           (task["id"], title.strip()[:300], f"agent log {run_id}"))
    return run_id


def events(app, run_id, after=0, limit=500):
    return [dict(row) for row in app.db.execute(
        "SELECT seq,at,type,text FROM run_events WHERE run=? AND seq>? ORDER BY seq LIMIT ?",
        (run_id, after, limit))]
