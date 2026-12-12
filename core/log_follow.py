"""Follow a log from a process started by the owner."""

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import time

from check_evidence import now, read_json
import agent_log
import budget
import provider_usage
from parser_storage import flush_session, session_data, small_session
import openrouter_usage
from session_usage import COUNT_KEYS, SessionUsage
from adapters import REGISTRY


ANCHOR = 4096
READ_SIZE = 512 * 1024
POLL_SECONDS = 1.0
STOPPED = "following stopped by the owner"
REWRITTEN = "log was rewritten"
INTERRUPTED = "following interrupted; resume manually"


def idle_timeout(task):
    value = read_json(Path(task["config"])).get("idle_timeout", 600)
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("idle_timeout: expected a positive number of seconds")
    return value


def _hash_prefix(path, size):
    digest = hashlib.sha256()
    with path.open("rb", buffering=0) as source:
        while size:
            data = source.read(min(size, READ_SIZE))
            if not data:
                raise ValueError(REWRITTEN)
            size -= len(data)
            digest.update(data)
    return digest


def start(app, task_id, path, protocol, executor=None):
    """Claim one durable watcher. When already claimed, return its ID without a new owner."""
    if protocol not in agent_log.PROTOCOLS:
        raise ValueError("Unsupported agent log format")
    adapter = REGISTRY[protocol]
    task = app.task(task_id)
    path = Path(path).resolve(strict=True)
    if not path.is_file():
        raise ValueError("The log must be a file")
    size = path.stat().st_size
    if size > agent_log.MAX_LOG:
        raise ValueError("The log is larger than 200 MB")
    idle_timeout(task)
    owner = secrets.token_hex(16)
    with app.db:
        app.db.execute("BEGIN IMMEDIATE")
        active = agent_log.active_follow(app.db, str(path))
        if active:
            if active["task"] != task_id:
                raise ValueError("This log is already followed on another card")
            return active["run"], None

        linked = agent_log.session_attachment(app.db, task_id, path, protocol)
        if linked:
            return linked, None
        app.db.execute("UPDATE log_followers SET owner=NULL,pid=NULL WHERE path=?", (str(path),))
        saved = app.db.execute("""
            SELECT f.run,r.log_protocol FROM log_followers f
            JOIN runs r ON r.id=f.run WHERE f.path=? AND r.task=? ORDER BY f.run DESC LIMIT 1
        """, (str(path), task_id)).fetchone()
        if saved:
            if saved["log_protocol"] != protocol:
                raise ValueError("Use Attach to reread this log in a different format")
            run = saved["run"]
        else:
            prior = app.db.execute("""
                SELECT id,status,log_size,log_sha256 FROM runs
                WHERE task=? AND stdout=? AND log_protocol=? AND argv='[]'
                ORDER BY id DESC LIMIT 1
            """, (task_id, str(path), protocol)).fetchone()
            run = None
            prefix_matches = (prior and prior["log_sha256"] is not None and prior["log_size"] <= size
                              and _hash_prefix(path, prior["log_size"]).hexdigest() == prior["log_sha256"])
            if prior and prior["log_sha256"] is not None and adapter.local_session and not prefix_matches:
                raise ValueError(REWRITTEN)
            if prior and adapter.snapshot(path):
                run = prior["id"]
            if prefix_matches and run is None:
                if prior["log_size"] == size and prior["status"] in ("completed", "failed", "quota", "auth"):
                    return prior["id"], None
                run = prior["id"]
                app.db.execute("DELETE FROM run_events WHERE run=?", (run,))
                app.db.execute("DELETE FROM usage_turns WHERE run=?", (run,))
                app.db.execute("DELETE FROM usage_parser_items WHERE run=?", (run,))
                agent_log.store_proposals(app.db, task_id, run, None)
                app.db.execute("""UPDATE runs SET log_sha256=NULL,log_size=0,
                                  usage=NULL,thread_id=NULL,final_message=NULL WHERE id=?""", (run,))
            if run is None:
                run = app.db.execute("""
                    INSERT INTO runs(task,executor,started,status,argv,cwd,exe,stdout,prompt,log_size,log_protocol)
                    VALUES (?,?,?,'following','[]','',?,?, '',0,?)
                """, (task_id, executor or protocol.removesuffix("-session"), now(), str(path), str(path), protocol)).lastrowid
            app.db.execute("INSERT INTO log_followers(run,path,last_growth) VALUES (?,?,?)",
                           (run, str(path), time.time()))
        app.db.execute("UPDATE log_followers SET owner=?,pid=?,last_growth=? WHERE run=?",
                       (owner, os.getpid(), time.time(), run))
        app.db.execute("UPDATE runs SET status='following',reason=NULL,finished=NULL WHERE id=?", (run,))
    return run, owner


def stop(app, task_id, run, reason=STOPPED, *, owner=None):
    with app.db:
        app.db.execute("BEGIN IMMEDIATE")
        row = app.db.execute("""
            SELECT f.owner,f.state,r.log_protocol FROM log_followers f
            JOIN runs r ON r.id=f.run WHERE r.task=? AND r.id=?
        """, (task_id, run)).fetchone()
        if row is None:
            return False
        if row["owner"] is None or (owner is not None and row["owner"] != owner):
            return False
        app.db.execute("UPDATE log_followers SET owner=NULL,pid=NULL WHERE run=?", (run,))
        status = "incomplete"
        if reason == STOPPED and row["state"]:
            saved = json.loads(row["state"])
            adapter = REGISTRY[row["log_protocol"]]
            if adapter.local_session and (saved.get("session_data") or {}).get("finished") == "completed":
                status = "completed"
            if adapter.provider_stream and provider_usage.has_requests(saved.get("provider_data")) \
                    and not saved["provider_data"]["open"] and not saved["protocol"]:
                status = "completed"
        app.db.execute("UPDATE runs SET status=?,reason=?,finished=? WHERE id=?", (status, reason, now(), run))
    return True


class LogCursor:
    """Read bounded appended bytes and retain only position, hashes and parser state."""

    def __init__(self, path, checkpoint, head=b"", tail=b"", pending=b""):
        self.path = Path(path)
        self.offset = checkpoint.get("offset") or 0
        self.identity = checkpoint.get("identity")
        self.overflow = checkpoint.get("overflow", False)
        self.last_bytes_read = 0
        self.digest = _hash_prefix(self.path, self.offset)
        if checkpoint.get("digest") and checkpoint["digest"] != self.digest.hexdigest():
            raise ValueError(REWRITTEN)
        pending_len = checkpoint.get("pending_len")
        if pending_len is not None:
            with self.path.open("rb") as source:
                head = source.read(min(self.offset, ANCHOR))
                source.seek(max(0, self.offset - ANCHOR))
                tail = source.read(min(self.offset, ANCHOR))
                source.seek(self.offset - pending_len)
                pending = source.read(pending_len)
        self.head, self.tail, self.pending = head, tail, pending

    def checkpoint(self):
        return {"offset": self.offset, "digest": self.digest.hexdigest(), "identity": self.identity,
                "overflow": self.overflow, "pending_len": len(self.pending)}

    def read_new(self):
        self.last_bytes_read = 0

        def read(source, count):
            data = source.read(count)
            self.last_bytes_read += len(data)
            return data

        try:
            source = self.path.open("rb", buffering=0)
        except FileNotFoundError as error:
            raise ValueError(REWRITTEN) from error
        with source:
            stat = os.fstat(source.fileno())
            identity = [stat.st_dev, stat.st_ino]
            if stat.st_size < self.offset or (self.identity is not None and identity != self.identity):
                raise ValueError(REWRITTEN)
            if stat.st_size > agent_log.MAX_LOG:
                raise ValueError("The log is larger than 200 MB")
            if self.head and read(source, len(self.head)) != self.head:
                raise ValueError(REWRITTEN)
            if self.tail and self.offset > len(self.head):
                source.seek(self.offset - len(self.tail))
                if read(source, len(self.tail)) != self.tail:
                    raise ValueError(REWRITTEN)
            source.seek(self.offset)
            count = min(READ_SIZE, stat.st_size - self.offset)
            data = read(source, count)
            if len(data) != count:
                raise ValueError(REWRITTEN)
            self.identity = identity
            return data, self.offset + count < stat.st_size

    def consume(self, data):
        self.digest.update(data)
        self.offset += len(data)
        if len(self.head) < ANCHOR:
            self.head = (self.head + data)[:ANCHOR]
        self.tail = (self.tail + data)[-ANCHOR:]
        lines = (self.pending + data).split(b"\n")
        self.pending = lines.pop()
        for line in lines:
            if self.overflow:
                self.overflow = False
            elif len(line) > agent_log.MAX_LINE:
                self.long_line()
            else:
                self.consume_line(line)
        if len(self.pending) > agent_log.MAX_LINE:
            if not self.overflow:
                self.long_line()
            self.overflow = True
        if self.overflow:
            self.pending = b""

class Companion(LogCursor):
    def __init__(self, path, protocol, task, started, ident, db, run, saved=None):
        super().__init__(path, saved or {})
        self.records = []
        self.usage = SessionUsage(REGISTRY[protocol].peer, saved and saved.get("session"),
                                  since=started, expected_id=ident, expected_cwd=task, records=self.records)
        session_data(db, run, "companion", self.usage.data)

    def consume_line(self, line):
        try:
            event = json.loads(line.decode("utf-8"))
        except (UnicodeError, ValueError):
            return
        if isinstance(event, dict):
            self.usage.project(event)

    def long_line(self):
        pass

    def checkpoint(self):
        return {**super().checkpoint(), "session": small_session(self.usage.data)}


class Follower(LogCursor):
    def __init__(self, app, task_id, run, owner):
        self.app, self.task_id, self.run, self.owner = app, task_id, run, owner
        record = app.db.execute("""
            SELECT f.*,r.log_size,r.log_sha256,r.log_protocol,r.started,r.thread_id FROM log_followers f
            JOIN runs r ON r.id=f.run WHERE f.run=? AND f.owner=?
        """, (run, owner)).fetchone()
        if record is None:
            raise ValueError("Following is no longer active")
        self.state = agent_log.LogState(record["log_protocol"])
        if record["state"]:
            saved = json.loads(record["state"])
            self.state.__dict__.update(saved)
        checkpoints = {"offset": record["log_size"], "digest": record["log_sha256"],
                       "identity": json.loads(record["identity"]) if record["identity"] else None,
                       "overflow": bool(record["overflow"]),
                       "pending_len": (self.state.__dict__.pop("pending_len", None)
                                       if self.state.adapter.bounded_cursor else None)}
        self.snapshots = self.state.adapter.snapshot(Path(record["path"]))
        self.sign = None
        self.snapshot_id = record["thread_id"]
        super().__init__(record["path"], {} if self.snapshots else checkpoints,
                         record["head"], record["tail"], record["pending"])
        self.state.bind_storage(app.db, run)
        self.started = record["started"]
        self.session = None
        self.session_path = None
        self.session_problem = None
        self.next_lookup = 0.0
        saved_session = app.db.execute("SELECT * FROM run_session_usage WHERE run=?", (run,)).fetchone()
        if saved_session and saved_session["path"] and saved_session["checkpoint"]:
            self.session_path = Path(saved_session["path"])
            public = json.loads(saved_session["data"])
            self.session_problem = public.get("problem")
            if not self.session_problem:
                try:
                    self.bind_session(json.loads(saved_session["checkpoint"]))
                except (OSError, ValueError):
                    self.session_problem = "The session log was rewritten or is unavailable"
        self.last_growth, self.last_event = record["last_growth"], record["last_event"]
        self.timeout = idle_timeout(app.task(task_id))

    def bind_session(self, saved=None):
        since = self.started
        # Shell redirection creates the output file before spawning the CLI. If the owner
        # attaches while that CLI is working, the file predates the watch request.
        birth = getattr(self.path.stat(), "st_birthtime", None)
        if birth is not None:
            since = min(since, datetime.fromtimestamp(birth, timezone.utc).isoformat())
        self.session = Companion(self.session_path, self.state.protocol_name, self.app.task(self.task_id)["repo"],
                                 since, self.state.thread_id, self.app.db, self.run, saved)

    def poll_session(self):
        state = self.state
        if state.adapter.companion is None or not state.thread_id or self.session_problem:
            return False
        if self.session is None:
            if time.monotonic() < self.next_lookup:
                return False
            self.next_lookup = time.monotonic() + 0.5
            self.session_path = state.adapter.companion(state.thread_id)
            if self.session_path is None:
                return False
            attached = self.app.db.execute("""SELECT 1 FROM runs
                WHERE log_protocol=? AND stdout=?""",
                (state.adapter.peer, str(self.session_path))).fetchone()
            if attached:
                self.session_path = None
                self.session_problem = "The session is already attached separately"
                return True
        try:
            if self.session is None:
                self.bind_session()
            changed = False
            # Drain everything already available before preferring the main log's final.
            for unused in range(8):
                data, backlog = self.session.read_new()
                if data:
                    self.session.consume(data)
                    changed = True
                if not backlog:
                    break
            if changed:
                self.last_event = now()
            return changed
        except (OSError, TypeError, ValueError):
            self.session_problem = "The session log was rewritten, does not match the card, or is unavailable"
            return True

    def consume_line(self, line):
        agent_log.consume_line(self.state, line)

    def consume(self, data):
        super().consume(data)
        self.last_growth = time.time()
        if self.state.events or self.state.session_data:
            self.last_event = now()

    def public_session(self, status):
        state = self.state
        public = agent_log.public_session(state)
        if self.session and not self.session_problem:
            measured = self.session.usage.public()
            known_model = (public or {}).get("model")
            public = {**(public or {}), **measured}
            public["model"] = measured["model"] or known_model
            if public["usage"] is None and state.live_placeholder and not (state.usage and any(state.usage.values())):
                public["not_reported"] = True
            if status in {"completed", "failed", "quota", "auth"} and public["usage"] is not None and state.usage:
                public["differences"] = {
                    key: {"session": public["usage"][key], "final": state.usage[key]} for key in COUNT_KEYS
                    if key in state.usage and key in public["usage"] and state.usage[key] != public["usage"][key]
                }
        if self.session_problem:
            public = {**(public or {}), "problem": self.session_problem}
        return public

    def long_line(self):
        self.state.protocol.append("line too long")
        self.state.record("protocol_error", f"Skipped a record longer than {agent_log.MAX_LINE} bytes")

    def store(self, status, reason):
        state = self.state
        is_session = state.adapter.bounded_cursor
        public = self.public_session(status)
        authoritative = status == "completed" or (state.adapter.final_result and bool(state.finals))
        usage = state.usage
        if not authoritative and public and public.get("usage") is not None:
            usage = public["usage"]
        with self.app.db:
            db = self.app.db
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM log_followers WHERE run=? AND owner=?",
                              (self.run, self.owner)).fetchone():
                return False
            if state.provider_data:
                meter = provider_usage.Meter(state.protocol_name, state.provider_data)
                public = provider_usage.claim_live(db, self.run, meter)
                usage = state.usage = public["usage"]
            if agent_log.overlapping_run(db, state.protocol_name, state.thread_id, self.run):
                status, reason = "duplicate", "This session already has a run from another log format"
                usage, public = None, None
            final = agent_log.final_message(state, status) if status != "following" else None
            finished = now() if status != "following" else None
            if finished:
                state.record("result", f"Result: {status}" + (f" · {reason}" if reason else ""))
            first = db.execute("SELECT COALESCE(MAX(seq),0) FROM run_events WHERE run=?", (self.run,)).fetchone()[0]
            db.executemany("INSERT INTO run_events VALUES (?,?,?,?,?)",
                           ((self.run, seq, now(), key, text)
                            for seq, (key, text) in enumerate(state.events, first + 1)))
            state.flush()
            if status != "duplicate":
                state.overlap |= agent_log.store_requests(db, self.run, state.request_records)
                if self.session:
                    state.overlap |= agent_log.store_requests(db, self.run, self.session.records)
                state.overlap |= openrouter_usage.register(db, self.run, state.openrouter_requests)
            state.openrouter_requests.clear()
            if state.overlap:
                public = agent_log.explain_openrouter_overlap(public, usage)
                usage = None
            if self.session:
                flush_session(self.session.usage.data)
            checkpoint = self.session.checkpoint() if self.session else None
            agent_log.store_session(db, self.run, public, self.session_path, checkpoint)
            if finished:
                agent_log.store_proposals(db, self.task_id, self.run, final)
            db.execute("""UPDATE runs SET status=?,reason=?,finished=?,usage=?,thread_id=?,final_message=?,
                          log_sha256=?,log_size=? WHERE id=?""",
                       (status, reason, finished, json.dumps(usage) if usage is not None else None,
                        state.thread_id, final, self.digest.hexdigest(), self.offset, self.run))
            budget.record(db, self.run)
            snapshot = state.checkpoint()
            if is_session:
                snapshot["pending_len"] = len(self.pending)
            db.execute("""UPDATE log_followers SET owner=?,pid=?,state=?,head=?,tail=?,pending=?,overflow=?,
                          identity=?,last_growth=?,last_event=? WHERE run=?""",
                       (None if finished else self.owner, None if finished else os.getpid(),
                        json.dumps(snapshot, ensure_ascii=False), b"" if is_session else self.head,
                        b"" if is_session else self.tail, b"" if is_session else self.pending,
                        self.overflow, json.dumps(self.identity), self.last_growth, self.last_event, self.run))
        state.events.clear()
        return not finished

    def read_snapshot(self):
        with self.path.open("rb") as reader:
            start = os.fstat(reader.fileno())
            signature = (start.st_ino, start.st_size, start.st_mtime_ns)
            if signature == self.sign:
                return False
            if start.st_size > agent_log.MAX_LOG:
                raise ValueError("The log is larger than 200 MB")
            data = reader.read(agent_log.MAX_LOG + 1)
            end = os.fstat(reader.fileno())
        if (end.st_size, end.st_mtime_ns) != signature[1:] or len(data) != start.st_size:
            return False
        try:
            value = json.loads(data.decode("utf-8-sig"))
        except (ValueError, UnicodeError):
            return False
        identity = self.state.adapter.snapshot_identity(value)
        if self.snapshot_id and self.snapshot_id != identity:
            raise ValueError("The selected file belongs to a different session")
        agent_log.read_provider_event(self.state, value)
        self.snapshot_id = self.state.thread_id
        self.sign = signature
        self.digest = hashlib.sha256(data)
        self.offset = len(data)
        self.last_event = now()
        self.last_growth = time.time()
        return True

    def step(self):
        if not self.app.db.execute("SELECT 1 FROM log_followers WHERE run=? AND owner=?",
                                   (self.run, self.owner)).fetchone():
            return False, False
        if self.snapshots:
            changed = self.read_snapshot()
            data, backlog = changed, False
        else:
            data, backlog = self.read_new()
            if data:
                self.consume(data)
        companion_changed = self.poll_session()
        if companion_changed:
            self.last_growth = time.time()
        quiet = time.time() - self.last_growth
        state = self.state
        terminal = bool(state.finals) and not state.open_turn
        if state.adapter.grace:
            terminal = (terminal or (bool(state.errors) and not state.open_turn)) and quiet >= min(
                state.adapter.grace, self.timeout)
        if terminal and not state.adapter.local_session and not backlog and not self.pending and not self.overflow:
            return self.store(*agent_log.classify(state)), False
        if not data and quiet >= self.timeout:
            if state.adapter.provider_stream:
                return self.store(*agent_log.classify(state)), False
            if state.adapter.local_session and (state.session_data or {}).get("finished") == "completed":
                return self.store("completed", "session is idle"), False
            return self.store("incomplete", "log stopped growing"), False
        if data or companion_changed:
            return self.store("following", None), backlog
        return True, False


def follow(app, task_id, run, owner, shutdown=None):
    if owner is None:
        return
    try:
        watcher = Follower(app, task_id, run, owner)
        while not (shutdown is not None and shutdown.is_set()):
            active, backlog = watcher.step()
            if not active:
                return
            if not backlog:
                if shutdown is None:
                    time.sleep(POLL_SECONDS)
                else:
                    shutdown.wait(POLL_SECONDS)
        stop(app, task_id, run, INTERRUPTED, owner=owner)
    except KeyboardInterrupt:
        stop(app, task_id, run, owner=owner)
    except (OSError, ValueError) as error:
        reason = REWRITTEN if str(error) == REWRITTEN or isinstance(error, FileNotFoundError) else str(error)
        stop(app, task_id, run, reason, owner=owner)
