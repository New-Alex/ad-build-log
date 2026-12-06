"""Loopback-only browser entry point for AD Build Log."""

import argparse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import threading
from urllib.parse import parse_qs, urlsplit


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "core"))
from acceptance import Acceptance, baseline_bytes, diff_for_path, git, git_paths, now, path_in_repo, read_json
import executor


STATIC = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}
INPUT_ERROR = (OSError, ValueError, TypeError, KeyError, sqlite3.Error, subprocess.CalledProcessError)
MAX_LOG = 250_000


class Panel(ThreadingHTTPServer):
    def __init__(self, port, database, config):
        self.database = Path(database).resolve()
        self.config = Path(config).resolve(strict=True)
        self.token = secrets.token_urlsafe(32)
        with closing(Acceptance(self.database).db):
            pass
        super().__init__(("127.0.0.1", port), Request)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"

    def start_check(self, app, task):
        prepared = app.prepare(task)
        worker = threading.Thread(target=self.run_check, args=(prepared,), daemon=False)
        try:
            worker.start()
        except RuntimeError as error:
            self.fail_attempt(prepared[0], error)
            raise
        return prepared[0]

    def start_run(self, app, task, name, note):
        prepared = executor.start_run(app, task, name, note)
        worker = threading.Thread(target=self.execute_run, args=(prepared,), daemon=False)
        worker.start()
        return prepared[0]

    def execute_run(self, prepared):
        try:
            app = Acceptance(self.database, initialize=False)
            with closing(app.db):
                executor.execute_run(app, prepared)
        except Exception as error:
            with closing(Acceptance(self.database, initialize=False).db) as db, db:
                db.execute("UPDATE runs SET status='internal_error', finished=?, reason=? "
                           "WHERE id=? AND status='running'", (now(), str(error), prepared[0]))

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

    def send_body(self, status, data, content_type="application/json"):
        if content_type == "application/json":
            data = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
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
        return (self.headers.get_all("Host") == [self.server.host]
                and origin in ([self.server.origin], [] if not modifying else [self.server.origin])
                and self.headers.get("Sec-Fetch-Site", "none") in ("none", "same-origin")
                and (not modifying or secrets.compare_digest(
                    self.headers.get("X-CSRF-Token", "").encode("utf-8"), self.server.token.encode("ascii")
                )))

    def do_GET(self):
        self.dispatch(False)

    def do_POST(self):
        self.dispatch(True)

    def dispatch(self, modifying):
        if not self.allowed(modifying):
            self.send_body(403, {"error": "Request rejected by the origin or CSRF check"})
            return
        try:
            url = urlsplit(self.path)
            if url.scheme or url.netloc:
                self.send_body(400, {"error": "Bad request address"})
                return
            if not modifying and url.path in STATIC:
                name, content_type = STATIC[url.path]
                self.send_body(200, (HERE / name).read_bytes(), content_type)
                return
            if not modifying and url.path == "/api/session":
                self.send_body(200, {"token": self.server.token})
                return
            queries = {key: values[0] for key, values in parse_qs(url.query).items()}
            app = Acceptance(self.server.database, initialize=False, readonly=not modifying)
            with closing(app.db):
                data = self.write_api(app, url.path) if modifying else self.read_api(app, url.path, queries)
            self.send_body(200 if data is not None else 404, data if data is not None else {"error": "Route not found"})
        except INPUT_ERROR as error:
            self.send_body(400, {"error": str(error)})

    def read_api(self, app, path, query):
        if path == "/api/tasks":
            return [dict(row) for row in app.db.execute("SELECT id,goal FROM tasks ORDER BY rowid")]
        if path == "/api/task":
            report = app.status(query["task"])
            report["summaries"] = [dict(row) for row in app.db.execute(
                "SELECT id,at,body FROM summaries WHERE task=? ORDER BY id DESC", (query["task"],)
            )]
            report["executors"] = sorted(read_json(self.server.config).get("executors", {}))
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
            run["events"] = executor.events(app, run["id"], int(query.get("after", "0")))
            run["stderr_tail"] = read_tail(run.pop("stderr"))[-4000:]
            run.pop("stdout")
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
            status = app.status(task["id"])
            if status["cleanup"]:
                archive = status["cleanup"]
                origin = Path(status["worktree"]["origin"])
                path_in_repo(origin, filename)
                content = baseline_bytes(origin, archive["head"], filename)
                if content is None and filename not in status["files"]:
                    raise ValueError("The file is not part of the card")
                patch = git(origin, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                            task["base"], archive["head"], "--", filename)
                return {"diff": patch.decode("utf-8", errors="replace"), "file": filename,
                        "content": (content or b"")[:MAX_LOG].decode("utf-8", errors="replace")}
            selected = path_in_repo(repo, filename)
            tracked = git_paths(git(repo, "ls-files", "-co", "--exclude-standard", "-z", "--", filename))
            if filename not in tracked and filename not in status["files"]:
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
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise ValueError("A JSON object is required")
        if path == "/api/tasks":
            brief = data["brief"]
            if not isinstance(brief, dict):
                raise ValueError("A JSON brief is required")
            brief = {**brief, "config": str(self.server.config)}
            return {"id": app.create(brief, self.server.config.parent)}
        if path == "/api/cleanup":
            return {"finished": app.cleanup(data["task"])}
        if path == "/api/check":
            return {"attempt": self.server.start_check(app, data["task"])}
        if path == "/api/close":
            manual = data.get("manual", [])
            if not isinstance(manual, list) or any(not isinstance(item, str) for item in manual):
                raise ValueError("A list of criteria for manual review is required")
            return {"decision": app.close(data["task"], data["who"], data["basis"],
                                          manual, data["fingerprint"])}
        if path == "/api/summary":
            app.summary(data["task"], data["body"], expected=data["fingerprint"])
            return {"saved": True}
        if path == "/api/resolve-stop":
            kind = data.get("kind", "check")
            if kind not in ("check", "run"):
                raise ValueError("kind: check or run")
            app.resolve_stop(int(data["attempt"]), data["who"], data["basis"], kind)
            return {"saved": True}
        if path == "/api/run":
            note = data.get("note", "")
            if not isinstance(note, str) or len(note) > 4000:
                raise ValueError("Brief note: a string of up to 4000 characters")
            return {"run": self.server.start_run(app, data["task"], data["executor"], note)}
        if path == "/api/run-stop":
            executor.stop_run(app, int(data["run"]))
            return {"saved": True}
        return None


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description="AD Build Log local task panel")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    with Panel(args.port, args.db, args.config) as server:
        print(server.origin, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
