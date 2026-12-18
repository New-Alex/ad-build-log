"""Loopback-only browser entry point for AD Build Log."""

import argparse
import errno
import socket
from contextlib import closing
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import threading
from time import monotonic
from urllib.parse import parse_qs, urlsplit


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "core"))
from acceptance import Acceptance
from check_evidence import diff_for_path, git, git_paths, now, path_in_repo
import agent_log
import log_follow
import openrouter_usage
import budget
import cost_report
import card_guidance
import setup_api
import collaboration
import panel_feed
import review_variants
import work_api


STATIC = {"/investigation.js": ("investigation.js", "text/javascript"),
          "/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css"),
          "/workspace.css": ("workspace.css", "text/css"), "/workspace.js": ("workspace.js", "text/javascript")}
INPUT_ERROR = (OSError, ValueError, TypeError, KeyError, sqlite3.Error, subprocess.CalledProcessError)
MAX_LOG = 250_000
MAX_REJECT_BODY = 1_000_000


class PortUnavailable(OSError):
    pass


class Panel(ThreadingHTTPServer):
    # Join active requests before releasing the database, including abandoned downloads.
    daemon_threads = False
    block_on_close = True

    def __init__(self, port, database, config):
        self.database = Path(database).resolve()
        self.config = Path(config).resolve() if config else None
        self.token = secrets.token_urlsafe(32)
        self.follow_shutdown = threading.Event()
        self.stream_slots = threading.BoundedSemaphore(24)
        self.check_lock = threading.Lock()
        self.check_workers = set()
        with closing(Acceptance(self.database).db):
            pass
        super().__init__(("127.0.0.1", port), Request)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            super().server_bind()
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EADDRINUSE) or getattr(error, "winerror", None) in (10013, 10048):
                raise PortUnavailable from error
            raise

    def server_close(self):
        self.follow_shutdown.set()
        super().server_close()
        with self.check_lock:
            workers = tuple(self.check_workers)
        for worker in workers:
            worker.join()

    def start_follow(self, app, task, path, protocol, executor):
        run, owner = log_follow.start(app, task, path, protocol, executor)
        if owner is not None:
            worker = threading.Thread(target=self.run_follow, args=(task, run, owner), daemon=True)
            try:
                worker.start()
            except RuntimeError:
                log_follow.stop(app, task, run, log_follow.INTERRUPTED, owner=owner)
                raise
        return run

    def run_follow(self, task, run, owner):
        app = Acceptance(self.database, initialize=False)
        with closing(app.db):
            try:
                log_follow.follow(app, task, run, owner, self.follow_shutdown)
            except Exception as error:
                log_follow.stop(app, task, run, str(error), owner=owner)

    def start_check(self, app, task, repeat=None):
        with self.check_lock:
            if self.follow_shutdown.is_set():
                raise ValueError("The panel is shutting down")
            prepared = app.prepare(task, repeat=repeat)
            worker = threading.Thread(target=self.run_check, args=(prepared,), daemon=False)
            self.check_workers.add(worker)
            try:
                worker.start()
            except RuntimeError as error:
                self.check_workers.remove(worker)
                self.fail_attempt(prepared[0], error)
                raise
            return prepared[0]

    def fail_attempt(self, attempt, error):
        with closing(Acceptance(self.database, initialize=False).db) as db, db:
            db.execute("""
                UPDATE attempts SET status='internal_error', finished=?, reason=?
                WHERE id=? AND status='running'
                """, (now(), str(error), attempt))

    def run_check(self, prepared):
        try:
            app = Acceptance(self.database, initialize=False)
            with closing(app.db):
                app.execute(prepared)
        except Exception as error:
            self.fail_attempt(prepared[0], error)
        finally:
            with self.check_lock:
                self.check_workers.discard(threading.current_thread())


def read_tail(filename):
    if not filename:
        return ""
    try:
        with Path(filename).open("rb") as stream:
            size = stream.seek(0, 2)
            stream.seek(max(0, size - MAX_LOG))
            data = stream.read(MAX_LOG).decode("utf-8", errors="replace")
    except FileNotFoundError:
        return ""
    return ("[Showing the last 250 KB]\n" if size > MAX_LOG else "") + data


class Request(BaseHTTPRequestHandler):
    server_version = "AD-Build-Log"

    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def send_body(self, status, data, content_type="application/json"):
        if content_type == "application/json":
            data = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; object-src 'none'; base-uri 'none'; "
                         "frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(data)

    def allowed(self, modifying):
        origin = self.headers.get_all("Origin", [])
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0] not in (self.server.host, f"localhost:{self.server.server_port}"):
            return False
        sites = self.headers.get_all("Sec-Fetch-Site", [])
        if sites in (["cross-site"], ["same-site"]):
            # A link may open the static shell. Data and tokens require separate same-origin requests.
            return (self.command == "GET" and self.path == "/" and not origin
                    and self.headers.get_all("Sec-Fetch-Mode") == ["navigate"]
                    and self.headers.get_all("Sec-Fetch-Dest") == ["document"])
        return ((origin == ["http://" + hosts[0]] or (not origin and not modifying))
                and sites in ([], ["none"], ["same-origin"])
                and (not modifying or secrets.compare_digest(
                    self.headers.get("X-CSRF-Token", "").encode("utf-8"), self.server.token.encode("ascii")
                )))

    def do_GET(self):
        self.dispatch(False)

    def do_POST(self):
        self.dispatch(True)

    def reject(self, status, message, modifying):
        if modifying and not self.body_consumed:
            lengths = self.headers.get_all("Content-Length", [])
            if (self.headers.get("Transfer-Encoding") or len(lengths) != 1
                    or not lengths[0].isascii() or not lengths[0].isdecimal() or len(lengths[0]) > 7
                    or int(lengths[0]) > MAX_REJECT_BODY):
                self.close_connection = True
            else:
                size = int(lengths[0])
                previous = self.connection.gettimeout()
                self.connection.settimeout(1)
                try:
                    if len(self.rfile.read(size)) != size:
                        self.close_connection = True
                except OSError:
                    self.close_connection = True
                finally:
                    self.connection.settimeout(previous)
        self.send_body(status, {"error": message})

    def dispatch(self, modifying):
        self.body_consumed = False
        if not self.allowed(modifying):
            self.reject(403, "Request rejected by the origin or CSRF check", modifying)
            return
        try:
            url = urlsplit(self.path)
            if url.scheme or url.netloc:
                self.reject(400, "Bad request address", modifying)
                return
            if not modifying and url.path in STATIC:
                name, content_type = STATIC[url.path]
                self.send_body(200, (HERE / name).read_bytes(), content_type)
                return
            if not modifying and url.path == "/api/session":
                self.send_body(200, {"token": self.server.token})
                return
            queries = {key: values[0] for key, values in parse_qs(url.query).items()}
            if not modifying and url.path == "/api/events":
                self.event_stream(queries)
                return
            app = Acceptance(self.server.database, initialize=False, readonly=not modifying)
            with closing(app.db):
                data = self.write_api(app, url.path) if modifying else self.read_api(app, url.path, queries)
            if not modifying and url.path == "/api/cost.csv":
                self.send_body(200, data.encode("utf-8"), "text/csv")
            else:
                self.send_body(200 if data is not None else 404, data if data is not None else {"error": "Route not found"})
        except ConnectionError:
            # Navigating away can close an in-flight file or card response.
            self.close_connection = True
        except INPUT_ERROR as error:
            self.reject(400, str(error), modifying)

    def event_stream(self, query):
        task = query["task"]
        after = max(0, int(self.headers.get("Last-Event-ID", query.get("after", "0"))))
        if not self.server.stream_slots.acquire(blocking=False):
            self.send_body(503, {"error": "Too many event streams"})
            return
        try:
            with closing(Acceptance(self.server.database, initialize=False, readonly=True).db) as db:
                if not db.execute("SELECT 1 FROM tasks WHERE id=?", (task,)).fetchone():
                    self.send_body(404, {"error": "Card not found"})
                    return
                self.close_connection = True
                self.connection.settimeout(5)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b"retry: 700\n: connected\n\n")
                self.wfile.flush()
                heartbeat = monotonic() + 8
                deadline = monotonic() + 55
                while not self.server.follow_shutdown.is_set() and monotonic() < deadline:
                    events = panel_feed.since(db, task, after)
                    for event in events:
                        after = event["seq"]
                        data = json.dumps(event, separators=(",", ":"))
                        self.wfile.write(f"id: {after}\nevent: change\ndata: {data}\n\n".encode("utf-8"))
                    if events or monotonic() >= heartbeat:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
                        heartbeat = monotonic() + 8
                    if len(events) < 250:
                        self.server.follow_shutdown.wait(0.035)
        except (OSError, sqlite3.Error):
            self.close_connection = True
        finally:
            self.server.stream_slots.release()

    def read_api(self, app, path, query):
        if path == "/api/adapter":
            import orchestrators
            return orchestrators.status(app)
        if path == "/api/certificate":
            import certificate
            return {"html": certificate.render(certificate.export(app, query["task"]), "html")}
        if path.startswith("/api/work/"):
            return work_api.read(app, path.removeprefix("/api/work/"), query)
        if path == "/api/tasks":
            tasks = []
            for row in app.db.execute("SELECT * FROM tasks ORDER BY rowid"):
                status = budget.evaluate(app.db, row)
                tasks.append({"id": row["id"], "goal": row["goal"],
                              **({"budget_state": status["state"]} if status else {})})
            return tasks
        if path in ("/api/cost", "/api/cost.csv"):
            with app.db:
                app.db.execute("BEGIN")
                result = cost_report.report(app.db, query.get("by", "day"), query.get("since"), query.get("until"))
            return cost_report.as_csv(result) if path.endswith(".csv") else result
        if path == "/api/review-stats":
            return app.review_stats(query.get("since"), query.get("until"))
        if path == "/api/task":
            report = app.status(query["task"])
            report["guidance"] = card_guidance.explain(report)
            report["summaries"] = [dict(row) for row in app.db.execute(
                "SELECT id,at,body FROM summaries WHERE task=? ORDER BY id DESC", (query["task"],)
            )]
            report["proposals"] = [dict(row) for row in app.db.execute(
                "SELECT number,title,source FROM proposals WHERE task=? ORDER BY number", (query["task"],))]
            return report
        if path == "/api/run":
            row = app.db.execute("SELECT * FROM runs WHERE task=? AND id=?",
                                 (query["task"], int(query["run"]))).fetchone()
            if row is None:
                raise ValueError("Run not found")
            run = dict(row)
            run["usage"] = json.loads(run["usage"]) if run["usage"] else None
            run["events"] = agent_log.events(app, run["id"], int(query.get("after", "0")))
            return run
        if path == "/api/summary":
            return app.summary(query["task"], save=False)
        if path == "/api/attempt":
            row = app.db.execute("SELECT * FROM attempts WHERE task=? AND id=?",
                                 (query["task"], int(query["attempt"]))).fetchone()
            if row is None:
                raise ValueError("Attempt not found")
            return {**dict(row), **{name: read_tail(row[name]) for name in ("stdout", "stderr")},
                    "outcome": app.attempt_outcome(dict(row))}
        if path == "/api/file":
            task = app.task(query["task"])
            repo = Path(task["repo"])
            filename = query["file"]
            selected = path_in_repo(repo, filename)
            tracked = git_paths(git(repo, "ls-files", "-co", "--exclude-standard", "-z", "--", filename))
            if filename not in tracked and filename not in app.status(task["id"])["files"]:
                raise ValueError("The file is not part of the card")
            diff = diff_for_path(repo, task["base"], filename)
            content = ""
            if selected.is_file():
                with selected.open("rb") as stream:
                    content = stream.read(MAX_LOG).decode("utf-8", errors="replace")
            return {"diff": diff, "file": filename, "content": content}
        return None

    def write_api(self, app, path):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("JSON is required")
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= 256_000 or self.headers.get("Transfer-Encoding"):
            raise ValueError("Invalid request size")
        body = self.rfile.read(size)
        self.body_consumed = True
        data = json.loads(body, parse_float=Decimal)
        if not isinstance(data, dict):
            raise ValueError("A JSON object is required")
        if path == "/api/mcp-setup":
            import mcp_server
            if data.get("action") == "connections":
                return [{"client": row["client"], "role": row["role"], "last_seen": row["last_seen"],
                         "connected": row["connected"]} for row in mcp_server.connections(app.db)]
            if data.get("action") != "preview" or set(data) != {"action", "agent", "role"}:
                raise ValueError("Expected a client and role")
            return mcp_server.setup_preview(self.server.database, data["agent"], data["role"])
        if path == "/api/investigate":
            import investigation
            if data.get("action") == "replay":
                raise ValueError("Use the card check window for local checks")
            return investigation.action(app, data)
        if path == "/api/adapter":
            import orchestrators
            if data["action"] == "confirm":
                orchestrators.confirm(app, data["token"])
            elif data["action"] == "disable":
                orchestrators.disable(app)
            elif data["action"] == "poll":
                orchestrators.poll(app)
            else:
                raise ValueError("Unknown adapter action")
            return orchestrators.status(app)
        if path == "/api/project-inspect":
            return setup_api.inspect(data)
        if path == "/api/project-save":
            return setup_api.save(app, data)
        if path == "/api/guided-card":
            return setup_api.create(app, data)
        if path == "/api/link-test":
            return setup_api.link(app, data)
        if path == "/api/work/variant":
            return review_variants.capture(app, data["task"], data["label"], data["fingerprint"])
        if path == "/api/receipts":
            app.task(data["task"])
            return openrouter_usage.attach(app.db, data["task"], data["path"])
        if path == "/api/tasks":
            brief = data["brief"]
            if not isinstance(brief, dict):
                raise ValueError("A JSON brief is required")
            if self.server.config is None:
                raise ValueError("Start the panel with --config to use a manual JSON brief")
            brief = {**brief, "config": str(self.server.config)}
            return {"id": app.create(brief, self.server.config.parent)}
        if path == "/api/check":
            return {"attempt": self.server.start_check(app, data["task"], data.get("attempt"))}
        if path == "/api/close":
            manual = data.get("manual", [])
            if not isinstance(manual, list) or any(not isinstance(item, str) for item in manual):
                raise ValueError("A list of criteria for manual review is required")
            by_policy = data.get("by_policy", False)
            if type(by_policy) is not bool:
                raise ValueError("by_policy: expected a boolean")
            return {"decision": app.close(data["task"], data["who"], data.get("basis"), manual,
                                          data["fingerprint"], by_policy=by_policy)}
        if path == "/api/summary":
            app.summary(data["task"], data["body"], expected=data["fingerprint"])
            return {"saved": True}
        if path == "/api/resolve-stop":
            app.resolve_stop(int(data["attempt"]), data["who"], data["basis"])
            return {"saved": True}
        if path == "/api/stop-follow":
            return {"stopped": log_follow.stop(app, data["task"], int(data["run"]))}
        if path in ("/api/attach-log", "/api/follow-log"):
            executor = data.get("executor") or None
            if executor is not None and (not isinstance(executor, str) or len(executor) > 100):
                raise ValueError("executor: a short name")
            declared_role = collaboration.role(data.get("role", "executor"))
            task = data["task"]
            fingerprint = app.status(task)["fingerprint"]
            action = self.server.start_follow if path == "/api/follow-log" else agent_log.attach
            run = action(app, task, data["path"], data["protocol"], executor)
            with app.db:
                collaboration.assign_run(app.db, task, run, fingerprint, declared_role)
            return {"run": run}
        return None


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="AD Build Log local task panel")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("Choose a port between 0 and 65535")
    try:
        panel = Panel(args.port, args.db, args.config)
    except PortUnavailable:
        parser.error(f"Port {args.port} is in use or unavailable. Retry with --port 0 "
                     "to choose a free port, then open the printed URL.")
    with panel as server:
        print(server.origin, flush=True)
        if args.open:
            import webbrowser
            webbrowser.open(server.origin)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
