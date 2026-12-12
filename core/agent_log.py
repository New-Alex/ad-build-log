"""Read a finished coding-agent log and attach it to a card.

The panel does not start agents. The owner runs Codex CLI (`codex exec --json`), Claude Code
(`claude -p --output-format stream-json --verbose`) or a tool built on them, and attaches the
saved log to the card. The panel reads the events, the final result and the token usage.
It does not trust what the agent says: the card is accepted only by the panel's own check.
"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

from check_evidence import now, require_text
from parser_storage import ParserItems, Turns, flush_session, replace_turns, small_session
from process_tree import process_alive
from claude_stream import AUTH_ERRORS, QUOTA_ERRORS
from session_usage import SessionUsage
from adapters import REGISTRY
import openrouter_usage
import budget
import provider_usage
import usage_ledger

MAX_LINE = 1_000_000          # one JSONL record; longer lines are reported and skipped
MAX_DIAGNOSTICS = 8
MAX_TEXT = 4_000              # stored text per event
MAX_LOG = 200_000_000         # bytes read from one log
PROPOSAL = re.compile(r"^\s*PROPOSAL:\s*(.+)$", re.M)
QUOTA = re.compile(r"quota|rate.?limit|usage limit|too many requests|429", re.I)
AUTH = re.compile(r"unauthori[sz]ed|401|403|forbidden|not logged in|login|auth", re.I)
USAGE_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens")
PROTOCOLS = tuple(REGISTRY)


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


def add_usage(previous, usage):
    total = dict(previous or {})
    for key, value in usage.items():
        if type(value) is int:
            total[key] = (total.get(key) or 0) + value
        else:
            total.setdefault(key, value)
    return total


class LogState:
    def __init__(self, protocol):
        self.protocol_name = protocol
        self.diagnostic = None
        self.final_text = None
        self.thread_id = None
        self.finals = []          # turn.completed / turn.failed in order
        self.errors = []
        self.skipped = 0
        self.saw_quota = False
        self.saw_auth = False
        self.usage = None
        self.messages = []
        self.protocol = []
        self.events = []          # (type, text) for the card history
        self.turns = []
        self.message_ids = {}
        self.open_turn = False
        self.live_placeholder = False
        self.model = None
        self.openrouter_requests = {}
        self.session_data = None
        self.provider_data = None
        self.storage = None
        self.overlap = False
        self.request_records = []

    @property
    def adapter(self):
        return REGISTRY[self.protocol_name]

    def bind_session_state(self, data):
        if self.storage:
            from parser_storage import session_data
            session_data(*self.storage, "main", data)

    def bind_storage(self, db, run):
        self.storage = (db, run)
        self.message_ids = ParserItems(db, run, "transcript:message", self.message_ids)
        if self.session_data:
            self.bind_session_state(self.session_data)
            self.turns = self.session_data["turns"]
        else:
            self.turns = Turns(db, run, "main", self.turns or None)
        if self.provider_data:
            self.provider_data = provider_usage.bind_storage(db, run, self.provider_data)

    def checkpoint(self):
        self.skipped += max(0, len(self.protocol) - MAX_DIAGNOSTICS)
        del self.protocol[MAX_DIAGNOSTICS:]
        omitted = [*self.errors[MAX_DIAGNOSTICS:], *(text[500:] for text in self.errors[:MAX_DIAGNOSTICS])]
        self.saw_quota |= any(QUOTA.search(text) for text in omitted)
        self.saw_auth |= any(AUTH.search(text) for text in omitted)
        del self.errors[MAX_DIAGNOSTICS:]
        self.protocol = [text[:500] for text in self.protocol]
        self.errors = [text[:500] for text in self.errors]
        state = {key: value for key, value in vars(self).items()
                 if key not in {"storage", "events", "turns", "message_ids", "openrouter_requests", "request_records"}}
        if self.session_data:
            state["session_data"] = small_session(self.session_data)
        if self.provider_data:
            state["provider_data"] = provider_usage.small_state(self.provider_data)
        return state

    def flush(self):
        self.message_ids.flush()
        if self.session_data:
            flush_session(self.session_data)
        else:
            self.turns.flush()

    def add_turn(self, usage):
        self.usage = add_usage(self.usage, usage)
        self.turns.append({"usage": usage, "total": self.usage, "at": now()})

    def revise_turn(self, index, usage):
        revised = self.turns[index]
        revised["usage"] = usage
        self.turns[index] = revised
        total = self.turns[index - 1]["total"] if index else None
        for position in range(index, len(self.turns)):
            turn = self.turns[position]
            total = add_usage(total, turn["usage"])
            turn["total"] = total
            self.turns[position] = turn
        self.usage = total

    def claude_total(self, usage):
        if not self.turns:
            self.add_turn(usage)
        self.usage = usage
        last = self.turns[-1]
        last["total"] = usage
        self.turns[-1] = last

    def record(self, kind, text):
        self.events.append((kind, str(text)[:MAX_TEXT]))


def consume_line(state, raw, complete=True):
    line = state.adapter.raw_line(raw.rstrip(b"\r"))
    if not line.strip():
        return
    try:
        options = state.adapter.json_options()
        event = json.loads(line.decode("utf-8"), **options)
        if not isinstance(event, dict):
            raise ValueError("not an object")
    except (UnicodeDecodeError, ValueError) as error:
        state.protocol.append(str(error))
        what = "Truncated last record" if not complete else "Line is not JSON"
        state.record("protocol_error", f"{what} ({len(line)} bytes): {error}")
        return
    state.adapter.feed(state, event)


def read_provider_event(state, event):
    batch = isinstance(event,list) or isinstance(event,dict) and (
        "usageEvents" in event or state.adapter.snapshot_identity and ("messages" in event or "$set" in event))
    initial = state.provider_data
    if state.storage and initial is None:
        initial = provider_usage.bind_storage(*state.storage, provider_usage.Meter(state.protocol_name).data)
    if batch and initial is not None:
        initial = provider_usage.copy_batch(initial)
    meter = provider_usage.Meter(state.protocol_name, initial)
    try:
        meter.consume(event)
    except (ValueError, TypeError) as error:
        state.protocol.append("Invalid provider usage record")
        state.record("protocol_error", str(error))
        return
    state.provider_data = meter.data
    state.usage = meter.usage() if not state.storage else state.usage
    state.thread_id = meter.data["session"]
    state.open_turn = meter.data["open"]


def consume_event(state, event):
    kind = event.get("type")
    if state.adapter.final_result and kind in ("claude.diagnostic", "claude.retry"):
        if kind == "claude.diagnostic":
            state.diagnostic = event["message"]
        state.record(kind, event["message"])
        return
    if kind == "claude.usage":
        if state.usage is None or not any(state.usage.values()):
            state.live_placeholder = not any(event["usage"].values())
        ident = event.get("id")
        generation = event.get("generation")
        had_usage = any(value for key, value in event["usage"].items() if key in usage_ledger.FIELDS)
        selected = {key: value for key, value in event["usage"].items()
                    if key in usage_ledger.FIELDS and type(value) is int}
        written = event["usage"].get("cache_creation_input_tokens")
        if type(written) is int:
            selected["cache_write_input_tokens"] = written
        if had_usage:
            state.request_records.append(("OpenRouter" if generation else "Claude Code",
                                          "" if generation else state.thread_id,
                                          generation or ident, event.get("model"), selected,
                                          None, state.protocol_name, not generation))
        if isinstance(ident, str) and ident:
            if ident in state.message_ids:
                index = state.message_ids[ident]
                if state.turns[index]["usage"] != event["usage"]:
                    state.revise_turn(index, event["usage"])
                    state.record(kind, f"Updated message usage · turn {index + 1}")
                return
            state.message_ids[ident] = len(state.turns)
        state.add_turn(event["usage"])
        state.record(kind, f"Message usage · turn {len(state.turns)}")
        return
    problem = malformed(event)
    if problem:
        state.protocol.append(problem)
        state.record("protocol_error", f"Malformed {kind or 'event'}: {problem}")
        return
    if kind == "thread.started":
        state.thread_id = str(event.get("thread_id"))
    elif kind == "turn.started":
        state.open_turn = True
    elif kind in ("turn.completed", "turn.failed"):
        state.open_turn = False
        state.finals.append(kind)
        if "turn.failed" in state.finals:
            state.finals = ["turn.failed", kind]
        else:
            state.finals = [kind]
        if kind == "turn.completed":
            if state.adapter.final_result:
                state.claude_total(event["usage"])
                state.final_text = event["final_text"]
                # A rejected request earlier in the session was retried and the run succeeded:
                # the diagnostic stays in the history, the outcome comes from the final result.
                state.diagnostic = None
            else:
                state.add_turn(event["usage"])
                state.request_records.append(("Codex", None, str(len(state.turns)), state.model,
                                              event["usage"], None, state.protocol_name, False))
        if kind == "turn.failed":
            if state.adapter.final_result and isinstance(event.get("usage"), dict):
                state.claude_total(event["usage"])
            error = event.get("error")
            state.errors.append(str(error.get("message", error)) if isinstance(error, dict) else str(error))
    elif kind == "error":
        state.errors.append(str(event.get("message", "")))
    elif kind == "item.completed" and (event.get("item") or {}).get("type") == "agent_message":
        state.messages = [str(event["item"].get("text", ""))]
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
        raise ValueError("Unsupported agent log format")
    state = LogState(protocol)
    if data is None:
        path = Path(path)
        if path.stat().st_size > MAX_LOG:
            raise ValueError(f"The log is larger than {MAX_LOG // 1_000_000} MB")
        data = path.read_bytes()
    if len(data) > MAX_LOG:
        raise ValueError(f"The log is larger than {MAX_LOG // 1_000_000} MB")
    if state.adapter.provider_stream:
        try:
            value = json.loads(data.decode("utf-8-sig"), **state.adapter.json_options())
        except (UnicodeError, ValueError):
            pass
        else:
            read_provider_event(state, value)
            return state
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
    if state.adapter.provider_stream:
        if state.protocol:
            return "incomplete", "Some records are not valid provider usage"
        if not provider_usage.has_requests(state.provider_data):
            return "incomplete", "Usage not reported"
        return ("incomplete", "The recorded turn is still open") if state.open_turn else ("completed", None)
    if state.adapter.local_session:
        finished = (state.session_data or {}).get("finished")
        if finished == "completed":
            return "completed", None
        return "incomplete", "No completed session turn"
    diagnostic = state.diagnostic if state.adapter.final_result else None
    if state.errors or "turn.failed" in state.finals or diagnostic:
        text = " | ".join([*state.errors, *([diagnostic] if diagnostic else [])]) or "turn.failed"
        if diagnostic in QUOTA_ERRORS:
            return "quota", "Quota or request limit: " + text[:500]
        if diagnostic in AUTH_ERRORS:
            return "auth", "Access or sign-in required: " + text[:500]
        if state.saw_quota or QUOTA.search(text):
            return "quota", "Quota or rate limit: " + text[:500]
        if state.saw_auth or AUTH.search(text):
            return "auth", "No access or not signed in: " + text[:500]
        return "failed", "The agent reported an error: " + text[:500]
    if state.open_turn or not state.finals or state.finals[-1] != "turn.completed":
        final = "successful result" if state.adapter.final_result else "turn.completed"
        return "incomplete", f"The log has no final {final} event (cut off or still running)"
    if state.protocol:
        return "completed", f"Completed, {len(state.protocol) + state.skipped} unreadable record(s) skipped"
    return "completed", None


def _usage(text):
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def store_requests(db, run, records):
    overlaps = False
    for provider, scope, ident, model, usage, at, source, revise in records:
        if ident is None:
            continue
        identity_scope = "" if provider == "OpenRouter" else scope or f"run:{run}"
        owner, _ = usage_ledger.request(db, run, provider, identity_scope,
                                        ident, model=model, usage=usage, source=source, observed_at=at, revise=revise)
        overlaps |= provider == "OpenRouter" and owner != run
    records.clear()
    return overlaps


def same_run(app, task_id, state, data, protocol, path):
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
            SELECT id,status,usage,thread_id,argv,log_sha256,log_size,log_protocol,stdout FROM runs
            WHERE task=? ORDER BY id DESC""", (task_id,)):
        if row["log_sha256"]:
            if row["log_size"] == 0 and row["stdout"] != str(path):
                continue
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


def store_turns(db, run, turns):
    replace_turns(db, run, turns)


def active_follow(db, path):
    for row in db.execute("""SELECT f.run,f.pid,r.task FROM log_followers f JOIN runs r ON r.id=f.run
                             WHERE f.path=? AND f.owner IS NOT NULL""", (path,)):
        if row["pid"] and process_alive(row["pid"]):
            return row
    return None


def public_session(state):
    if state.provider_data:
        return provider_usage.Meter(state.protocol_name, state.provider_data).public()
    if state.session_data:
        return SessionUsage(state.protocol_name, state.session_data).public()
    public = {"model": state.model} if state.model else {}
    if state.live_placeholder:
        public["unreported_turns"] = True
        if not any((state.usage or {}).values()):
            public["not_reported"] = True
    return public or None


def explain_openrouter_overlap(public, original):
    return {**(public or {}), "usage": None, "excluded_usage": original,
            "problem": "This log includes requests already counted from another source. Its combined usage is excluded."}


def store_session(db, run, public, path=None, checkpoint=None):
    if public is None:
        db.execute("DELETE FROM run_session_usage WHERE run=?", (run,))
    else:
        db.execute("INSERT OR REPLACE INTO run_session_usage VALUES (?,?,?,?)",
                   (run, str(path) if path else None, json.dumps(public),
                    json.dumps(checkpoint) if checkpoint else None))


def session_attachment(db, task, path, protocol):
    if not REGISTRY[protocol].local_session:
        return
    row = db.execute("""SELECT r.id,r.task FROM run_session_usage s
                        JOIN runs r ON r.id=s.run WHERE s.path=? ORDER BY r.id LIMIT 1""", (str(path),)).fetchone()
    if row:
        if row["task"] != task:
            raise ValueError("This session is already linked to another card")
        return row["id"]


def overlapping_run(db, protocol, thread_id, run=None):
    if not thread_id:
        return None
    peer = REGISTRY[protocol].peer
    if peer is None:
        return None
    return db.execute("""SELECT id FROM runs WHERE log_protocol=? AND thread_id=? AND status!='duplicate'
                        AND (? IS NULL OR id!=?) ORDER BY id LIMIT 1""", (peer, thread_id, run, run)).fetchone()


def final_message(state, status):
    if state.adapter.final_result:
        return state.final_text if status == "completed" else None
    return state.messages[-1] if status != "duplicate" and state.messages else None


def store_proposals(db, task, run, final):
    source = f"agent log {run}"
    db.execute("DELETE FROM proposals WHERE task=? AND source=?", (task, source))
    for title in PROPOSAL.findall(final or ""):
        db.execute("INSERT INTO proposals(task,title,source) VALUES (?,?,?)", (task, title.strip()[:300], source))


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
    final = final_message(state, status)
    state.record("result", f"Result: {status}" + (f" · {reason}" if reason else ""))
    name = executor or protocol.removesuffix("-session")
    usage = json.dumps(state.usage) if state.usage else None
    digest = hashlib.sha256(data).hexdigest()
    with app.db:
        app.db.execute("BEGIN IMMEDIATE")
        active = active_follow(app.db, str(path))
        if active:
            if active["task"] != task_id:
                raise ValueError("This log is already followed on another card")
            return active["run"]
        newer = app.db.execute("""SELECT 1 FROM runs WHERE task=? AND stdout=?
                                  AND log_protocol=? AND log_size>? AND status!='duplicate' LIMIT 1""",
                               (task_id, str(path), protocol, len(data))).fetchone()
        if newer and path.stat().st_size > len(data):
            raise ValueError("The log grew while it was read. Attach it again")
        existing = session_attachment(app.db, task_id, path, protocol)
        if existing:
            return existing
        if overlapping_run(app.db, protocol, state.thread_id):
            raise ValueError("This session already has a run from another log format")
        if state.adapter.provider_stream:
            prior = app.db.execute("""SELECT id,thread_id,log_sha256 FROM runs WHERE task=? AND stdout=?
                                    AND log_protocol=? ORDER BY id DESC LIMIT 1""", (task_id,str(path),protocol)).fetchone()
            if prior and prior["thread_id"] and prior["thread_id"] != state.thread_id:
                raise ValueError("The selected file belongs to a different session")
            if prior:
                run_id,match=prior["id"],"same" if prior["log_sha256"] == digest else "grown"
            else:
                run_id,match=same_run(app,task_id,state,data,protocol,path)
        elif state.adapter.local_session:
            prior = app.db.execute("""SELECT id,log_size,log_sha256 FROM runs
                WHERE task=? AND stdout=? AND log_protocol=? AND status!='duplicate'
                ORDER BY id DESC LIMIT 1""", (task_id, str(path), protocol)).fetchone()
            if prior and prior["log_sha256"] is not None:
                if (prior["log_size"] > len(data)
                        or hashlib.sha256(data[:prior["log_size"]]).hexdigest() != prior["log_sha256"]):
                    raise ValueError("log was rewritten")
                run_id, match = prior["id"], "same" if prior["log_size"] == len(data) else "grown"
            else:
                run_id, match = same_run(app, task_id, state, data, protocol, path)
        else:
            run_id, match = same_run(app, task_id, state, data, protocol, path)
        if match == "same":
            follower = app.db.execute("SELECT 1 FROM log_followers WHERE run=?", (run_id,)).fetchone()
            if follower and status != app.db.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()[0]:
                match = "grown"
        if match == "same":
            overlap = store_requests(app.db, run_id, state.request_records)
            if openrouter_usage.register(app.db, run_id, state.openrouter_requests) or overlap:
                saved = app.db.execute("SELECT * FROM run_session_usage WHERE run=?", (run_id,)).fetchone()
                source = json.loads(saved["data"]) if saved else public_session(state)
                store_session(app.db, run_id, explain_openrouter_overlap(source,state.usage),
                              saved["path"] if saved else None,
                              json.loads(saved["checkpoint"]) if saved and saved["checkpoint"] else None)
                app.db.execute("UPDATE runs SET usage=NULL WHERE id=?", (run_id,))
            budget.record(app.db, run_id)
            return run_id
        if match == "grown":
            previous_protocol = app.db.execute("SELECT log_protocol FROM runs WHERE id=?", (run_id,)).fetchone()[0]
            if previous_protocol != protocol:
                app.db.execute("DELETE FROM usage_parser_items WHERE run=?", (run_id,))
                app.db.execute("DELETE FROM usage_turns WHERE run=? AND stream!='main'", (run_id,))
                app.db.execute("DELETE FROM run_session_usage WHERE run=?", (run_id,))
                openrouter_usage.reconcile(app.db, run_id, state.openrouter_requests)
                app.db.execute("""DELETE FROM usage_requests WHERE run=? AND provider!='@run' AND receipt=0
                                  AND source NOT IN ('agent-log','openrouter-receipt')""", (run_id,))
            elif state.adapter.final_result:
                openrouter_usage.reconcile(app.db, run_id, state.openrouter_requests)
            app.db.execute("""
                UPDATE runs SET executor=?,finished=?,status=?,reason=?,exe=?,thread_id=?,usage=?,
                                final_message=?,stdout=?,log_sha256=?,log_size=?,log_protocol=?
                WHERE id=?
                """, (name, now(), status, reason, str(path), state.thread_id, usage, final, str(path),
                      digest, len(data), protocol, run_id))
            app.db.execute("DELETE FROM run_events WHERE run=?", (run_id,))
            app.db.execute("DELETE FROM log_followers WHERE run=?", (run_id,))
        else:
            run_id = app.db.execute("""
                INSERT INTO runs(task,executor,started,finished,status,reason,argv,cwd,exe,thread_id,
                                 usage,final_message,stdout,prompt,log_sha256,log_size,log_protocol)
                VALUES (?,?,?,?,?,?,'[]','',?,?,?,?,?,'',?,?,?)
                """, (task["id"], name, now(), now(), status, reason, str(path), state.thread_id,
                      usage, final, str(path), digest, len(data), protocol)).lastrowid
        public = public_session(state)
        if state.adapter.provider_stream and state.provider_data:
            public = provider_usage.claim(app.db, run_id, provider_usage.Meter(protocol,state.provider_data))
            app.db.execute("UPDATE runs SET usage=? WHERE id=?",
                           (json.dumps(public["usage"]) if public["usage"] is not None else None,run_id))
        app.db.executemany("INSERT INTO run_events VALUES (?,?,?,?,?)",
                           ((run_id, seq, now(), kind, text)
                            for seq, (kind, text) in enumerate(state.events, 1)))
        store_turns(app.db, run_id, state.turns)
        overlap = store_requests(app.db, run_id, state.request_records)
        overlap |= openrouter_usage.register(app.db, run_id, state.openrouter_requests)
        if overlap:
            public = explain_openrouter_overlap(public, state.usage)
            app.db.execute("UPDATE runs SET usage=NULL WHERE id=?", (run_id,))
        if overlap or state.adapter.local_session or not app.db.execute(
            "SELECT 1 FROM run_session_usage WHERE run=? AND path IS NOT NULL", (run_id,)
        ).fetchone():
            store_session(app.db, run_id, public)
        store_proposals(app.db, task_id, run_id, final)
        budget.record(app.db, run_id)
    return run_id


def events(app, run_id, after=0, limit=500):
    return [dict(row) for row in app.db.execute(
        "SELECT seq,at,type,text FROM run_events WHERE run=? AND seq>? ORDER BY seq LIMIT ?",
        (run_id, after, limit))]
