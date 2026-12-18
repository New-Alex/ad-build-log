"""Standard-input and standard-output Model Context Protocol server."""
import argparse
from collections import deque
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from time import monotonic
from uuid import uuid4

import agent_log
from acceptance import Acceptance
import card_guidance
import collaboration as review
from check_evidence import now

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
VERSIONS = (MODERN, *LEGACY)
PREFIX = "io.modelcontextprotocol/"
MAX_LINE = 128 * 1024
RATE = 60
CLIENTS = ("claude-code", "codex", "gemini", "cursor")
STR = {"type": "string"}
REFERENCE = {"oneOf": [
    {"type": "object", "properties": {"test": STR}, "required": ["test"], "additionalProperties": False,
     "description": "A named test, for example {\"test\": \"test_missing_value\"}"},
    {"type": "object", "properties": {"file": STR, "line": {"type": "integer", "minimum": 1},
     "side": {"enum": ["old", "new"]}}, "required": ["file", "line"], "additionalProperties": False,
     "description": "A diff anchor, for example {\"file\": \"progress.py\", \"line\": 17}"},
]}


def schema(required, **properties):
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def card_schema(extra=(), **properties):
    return schema(["task", *extra], task=STR, **properties)


TOOLS = {
    "list_cards": ("List open cards", schema([])),
    "get_card": ("Read the brief, current fingerprint, evidence and diff", card_schema()),
    "why": ("Explain the next step and every acceptance blocker", card_schema()),
    "run_check": ("Run the owner-configured check on the card", card_schema()),
    "submit_evidence": ("Attach a log from an approved local folder",
                        card_schema(("path", "protocol"), path=STR, protocol=STR)),
    "submit_review": ("Record a review message against an explicit current or historical fingerprint",
                      card_schema(("fingerprint", "message"), fingerprint=STR,
                        message={"type": "object", "required": ["criterion", "body"], "properties": {
                          "kind": {"enum": list(review.KINDS)}, "criterion": STR, "body": STR,
                          "verdict": {"enum": list(review.VERDICTS)}, "severity": {"enum": list(review.SEVERITIES)},
                          "reproduction": STR, "references": {"type": "array", "items": REFERENCE, "maxItems": 8},
                          "reply_to": {"type": "integer"}}, "additionalProperties": False})),
    "propose_card": ("Submit a proposal for the owner to consider", card_schema(("title",), title=STR)),
    "ask_owner": ("Save a question for the owner", card_schema(("question",), question=STR)),
}


class RpcError(ValueError):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code, self.data = code, data


def reply(result, modern=False):
    return {**({"resultType": "complete"} if modern else {}), **result}


def command_result(value, modern=False, error=False):
    return reply({"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
                  "isError": error}, modern)


def approved_log(path, repo, roots):
    given = Path(review.text(path, "Path"))
    if not given.is_absolute():
        given = repo / given
    path = given.resolve(strict=True)
    allowed = (repo.resolve(), *roots)
    if (not path.is_file() or path.suffix.lower() not in {".jsonl", ".ndjson", ".json"}
            or not any(path.is_relative_to(root) for root in allowed)
            or any(part.casefold() == ".git" for part in path.parts)):
        raise ValueError("Log must be a JSON or JSONL file in the repository or an approved session folder")
    return path


class Server:
    def __init__(self, app, role, model, roots):
        self.app, self.role, self.model, self.roots = app, role, model, roots
        self.ready = False
        self.legacy_actor = None
        self.session = uuid4().hex
        self.actors = {}
        self.requests = deque()
        from ad_build_log import __version__
        self.info = {"name": "ad-build-log", "version": __version__}

    def actor(self, info):
        if not isinstance(info, dict):
            raise RpcError(-32602, "Client information must be an object")
        return review.identity(info.get("name", "unknown MCP client"), self.model, self.role)

    def touch(self, actor):
        self.actors[actor[0]] = actor
        review.contact(self.app.db, self.session, actor)

    def call(self, method, params, notification):
        meta = params.get("_meta", {})
        if not isinstance(meta, dict):
            raise RpcError(-32602, "Metadata must be an object")
        version = meta.get(PREFIX + "protocolVersion")
        modern = version is not None or method == "server/discover"
        if modern and version != MODERN:
            raise RpcError(-32022, "Unsupported protocol version", {"requested": version, "supported": list(VERSIONS)})
        capabilities = {"tools": {}}
        if method == "server/discover":
            # Some deployed clients still require top-level serverInfo while
            # the current protocol carries identity in result metadata.
            return reply({"supportedVersions": [MODERN], "capabilities": capabilities,
                          "serverInfo": self.info, "ttlMs": 0, "cacheScope": "private",
                          "_meta": {PREFIX + "serverInfo": self.info}}, True)
        if method == "initialize" and not modern:
            if self.legacy_actor or notification:
                raise RpcError(-32600, "Invalid initialization")
            self.legacy_actor = self.actor(params.get("clientInfo"))
            self.touch(self.legacy_actor)
            requested = params.get("protocolVersion")
            return {"protocolVersion": requested if requested in LEGACY else LEGACY[0],
                    "serverInfo": self.info, "capabilities": capabilities}
        if method == "notifications/initialized" and notification and self.legacy_actor:
            self.ready = True
            return {}
        if notification:
            return {}
        if method == "ping":
            return reply({}, modern)
        if not modern and not self.ready:
            raise RpcError(-32600, "Complete initialization first")
        actor = self.actor(meta.get(PREFIX + "clientInfo", {})) if modern else self.legacy_actor
        self.touch(actor)
        if method == "tools/list":
            return reply({"tools": [
                {"name": name, "description": description, "inputSchema": shape,
                 **({"annotations": {"readOnlyHint": True}} if name in {"list_cards", "get_card", "why"} else {})}
                for name, (description, shape) in TOOLS.items()],
                          **({"ttlMs": 0, "cacheScope": "private"} if modern else {})}, modern)
        if method != "tools/call":
            raise RpcError(-32601, "Method not found")
        try:
            return command_result(self.tool(params.get("name"), params.get("arguments", {}), actor), modern)
        except (ValueError, OSError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError):
            error = sys.exc_info()[1]
            return command_result({"error": str(error) if type(error) is ValueError else "The operation could not be completed"},
                                  modern, error=True)

    def tool(self, name, args, actor):
        spec = TOOLS.get(name) if isinstance(name, str) else None
        if spec is None:
            raise ValueError("Unknown tool")
        shape = spec[1]
        if (not isinstance(args, dict) or set(args) - shape["properties"].keys()
                or set(shape["required"]) - args.keys()):
            raise ValueError("Invalid tool arguments")
        app = self.app
        if name == "list_cards":
            results = []
            for row in app.db.execute("SELECT id,goal FROM tasks ORDER BY rowid"):
                report = app.snapshot(row["id"])
                if not report["closed"]:
                    results.append({**dict(row), "confirmed": sum(c["state"] == "confirmed" for c in report["criteria"]),
                                    "criteria": len(report["criteria"])})
            return results
        task = review.text(args["task"], "Card ID", 120)
        report = app.snapshot(task)
        fingerprint = report["fingerprint"]
        if name == "get_card":
            return review.card_view(app, report, actor)
        if name == "why":
            return card_guidance.explain(report)
        if name == "run_check":
            ident = app.run(task)
            row = app.db.execute("SELECT id,status,reason,exit_code,after FROM attempts WHERE id=?", (ident,)).fetchone()
            with app.db:
                review.record(app.db, task, None, row["after"] or fingerprint, "check", actor, {"attempt": ident})
            return dict(row)
        if name == "submit_review":
            if not isinstance(args["message"], dict):
                raise ValueError("Review message must be an object")
            return review.submit(app, task, args["fingerprint"], actor, args["message"])
        if name == "submit_evidence":
            path = approved_log(args["path"], Path(report["task"]["repo"]), self.roots)
            protocol = review.text(args["protocol"], "Protocol", 80)
            run = agent_log.attach(app, task, path, protocol)
            with app.db:
                review.assign_run(app.db, task, run, fingerprint, actor[2])
                ident = review.record(app.db, task, None, fingerprint, "evidence", actor, {"run": run})
            return {"run": run, "message": ident}
        kind = "proposal" if name == "propose_card" else "question"
        field = "title" if kind == "proposal" else "question"
        body = review.text(args[field], field.capitalize(), 500 if field == "title" else 4000)
        with app.db:
            app.db.execute("BEGIN IMMEDIATE")
            current = app.snapshot(task)
            if current["closed"]:
                raise ValueError("This card is already accepted")
            ident = review.record(app.db, task, None, current["fingerprint"], kind, actor, {"body": body})
            if kind == "proposal":
                app.db.execute("INSERT INTO proposals(task,title,source) VALUES (?,?,?)",
                               (task, body, f"MCP · {actor[0]} · {actor[2]}"))
        return {"id": ident}

    def receive(self, line):
        ident = None
        notified = False
        try:
            try:
                message = json.loads(line, parse_constant=lambda _: None)
            except (ValueError, UnicodeError, RecursionError):
                raise RpcError(-32700, "Parse error") from None
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
                raise RpcError(-32600, "Invalid request")
            ident = message.get("id")
            notified = "id" not in message
            if not notified and type(ident) not in (str, int):
                ident = None
                raise RpcError(-32600, "Invalid request ID")
            params = message.get("params", {})
            if not isinstance(params, dict):
                raise RpcError(-32602, "Parameters must be an object")
            at = monotonic()
            while self.requests and at - self.requests[0] >= 60:
                self.requests.popleft()
            if len(self.requests) >= RATE:
                raise RpcError(-33001, "Request rate exceeded")
            self.requests.append(at)
            result = self.call(message["method"], params, notified)
            return None if notified else {"jsonrpc": "2.0", "id": ident, "result": result}
        except RpcError as error:
            return None if notified else fault(error.code, str(error), ident, error.data)
        except (ValueError, OSError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError):
            return None if notified else fault(-32603, "Internal error", ident)

    def serve(self, source, target):
        try:
            while line := source.readline(MAX_LINE + 1):
                if len(line) > MAX_LINE:
                    while line and not line.endswith(b"\n"):
                        line = source.readline(MAX_LINE + 1)
                    result = fault(-32600, "Request exceeds 128 KiB")
                else:
                    result = self.receive(line)
                if result is not None:
                    target.write((json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))
                    target.flush()
        finally:
            for actor in self.actors.values():
                review.contact(self.app.db, self.session, actor, connected=False)


def fault(code, message, ident=None, data=None):
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message,
                                                   **({"data": data} if data else {})}}


def main(command, argv):
    parser = argparse.ArgumentParser(prog="ad-build-log " + command)
    parser.add_argument("--db", required=True, type=Path)
    if command != "mcp-check":
        parser.add_argument("--role", choices=review.ROLES, default="executor")
        parser.add_argument("--model", default="not declared")
        parser.add_argument("--session-root", action="append", type=Path, default=[])
    if command == "mcp-config":
        parser.add_argument("--agent", required=True, choices=CLIENTS)
    args = parser.parse_args(argv)
    try:
        if command == "mcp-config":
            heading, snippet = configuration(args)
            print(heading, file=sys.stderr)
            if hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(encoding="utf-8")
            print(snippet)
            return 0
        app = Acceptance(args.db)
        with closing(app.db):
            if command == "mcp-check":
                print(json.dumps(connections(app.db), ensure_ascii=False, indent=2))
                return 0
            home = Path.home()
            roots = tuple(path.resolve() for path in (
                home / ".codex" / "sessions", home / ".claude" / "projects", *args.session_root))
            Server(app, args.role, review.text(args.model, "Model", 120), roots).serve(sys.stdin.buffer, sys.stdout.buffer)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(str(error), file=sys.stderr)
        return 2
    return 0


def connections(db):
    from process_tree import process_alive
    active, previous = [], []
    for record in db.execute("""SELECT client,model,role,last_seen,connected,pid
            FROM review_clients ORDER BY last_seen DESC"""):
        if not record["connected"] and len(previous) >= 100:
            continue
        row = dict(record)
        row["connected"] = bool(row["connected"] and process_alive(row["pid"]))
        (active if row["connected"] else previous).append(row)
    return active + previous[:max(0, 100 - len(active))]


def setup_preview(database, agent, role):
    if agent not in CLIENTS or role not in review.ROLES:
        raise ValueError("Select a supported client and role")
    args = argparse.Namespace(db=database, agent=agent, role=role, model="not declared", session_root=[])
    heading, snippet = configuration(args)
    return {"destination": heading.removeprefix("# "), "snippet": snippet,
            "format": "TOML" if agent == "codex" else "JSON"}


def configuration(args):
    # Preserve the venv interpreter symlink. Do not resolve imports from the client's checkout.
    executable = str(Path(sys.executable).absolute())
    values = ["-E", "-P"]
    root = Path(__file__).resolve().parents[1]
    if (root / "ad_build_log" / "__main__.py").is_file():
        values.extend(["-c", "import sys,runpy;sys.path.insert(0,sys.argv.pop(1));"
                       "runpy.run_module('ad_build_log',run_name='__main__')", str(root)])
    else:
        values.extend(["-m", "ad_build_log"])
    values.extend(["mcp", "--db", str(args.db.resolve()), "--role", args.role, "--model", args.model])
    for root in args.session_root:
        values.extend(["--session-root", str(root.resolve())])
    settings = {"command": executable, "args": values}
    if args.agent == "codex":
        return ('# Add to ~/.codex/config.toml', '[mcp_servers.build-log]\ncommand = '
                + json.dumps(executable, ensure_ascii=False) + "\nargs = " + json.dumps(values, ensure_ascii=False))
    destination = {"claude-code": ".mcp.json at your project root",
                   "gemini": ".gemini/settings.json", "cursor": ".cursor/mcp.json"}
    return "# Merge into " + destination[args.agent], json.dumps(
        {"mcpServers": {"build-log": settings}}, indent=2, ensure_ascii=False)
