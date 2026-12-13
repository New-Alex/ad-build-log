"""Owner-approved, file-only orchestration routes."""

import hashlib
import json
from pathlib import Path
import re
import secrets

from check_evidence import git
from . import mco


def migrate(db, timestamp):
    db.execute("""CREATE TABLE adapter_control(
        id INTEGER PRIMARY KEY CHECK(id=1), state TEXT, token TEXT, routes TEXT)""")
    db.execute("""CREATE TABLE adapter_streams(
        log TEXT PRIMARY KEY, identity TEXT NOT NULL, offset INTEGER NOT NULL, session TEXT)""")


def _routes(store):
    record = store.db.execute("SELECT * FROM adapter_control").fetchone()
    return (record["state"], record["token"], json.loads(record["routes"])) if record else (
        "disabled", None, [])


def status(store):
    state, token, routes = _routes(store)
    result = dict(name=mco.name, state=state, reads=[], sessions=[])
    if state == "pending":
        result["token"] = token
    for route in routes:
        result["reads"].append(
            "{log} → {task} ({repo}), {brief}, {config}, {role} {provider}/{model} [{invocation_id}]"
            .format(**route))
    for row in store.db.execute("SELECT session FROM adapter_streams WHERE session IS NOT NULL"):
        result["sessions"].append(json.loads(row[0]))
    return result


def _local(path):
    if str(path).startswith(("//", "\\\\")):
        raise ValueError("Use a local path")
    return Path(path).resolve()


def _read(path):
    if not path.is_file() or path.stat().st_size > 1_048_576:
        raise ValueError("Expected a local file up to 1 MiB")
    return path.read_bytes()


def _brief(path):
    raw = _read(path)
    brief = json.loads(raw.decode("utf-8-sig"))
    repo = _local(path.parent / brief["repo"])
    config = _local(path.parent / brief["config"])
    digest = hashlib.sha256(raw).hexdigest() + hashlib.sha256(_read(config)).hexdigest()
    if not repo.is_dir():
        raise ValueError("Expected local Git working copy")
    return brief, dict(brief=str(path), repo=str(repo), config=str(config), digest=digest, task=brief["id"])


def enable(store, name, manifest):
    if name != mco.name:
        raise ValueError("Expected mco")
    path = _local(manifest)
    entries = json.loads(_read(path).decode("utf-8-sig"))
    if not isinstance(entries, list) or not 1 <= len(entries) <= 32:
        raise ValueError("Expected one to 32 routes")
    routes = []
    for item in entries:
        _, route = _brief(_local(path.parent / item["brief"]))
        route["log"] = str(_local(path.parent / item["log"]))
        if Path(route["log"]).suffix.lower() != ".jsonl":
            raise ValueError("Use a separate .jsonl stream for each job")
        for key in ("invocation_id", "model", "provider", "role"):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,119}", item[key]):
                raise ValueError("Invalid route field")
            route[key] = item[key]
        if route["role"] not in ("executor", "reviewer", "arbiter"):
            raise ValueError("Expected executor, reviewer or arbiter")
        if any(Path(route["repo"]) == Path(r["repo"]) or Path(route["log"]) == Path(r["log"])
               or route["task"] == r["task"] for r in routes):
            raise ValueError("Give each job a separate log, card ID and working copy")
        routes.append(route)
    with store.db:
        store.db.execute("DELETE FROM adapter_streams")
        store.db.execute("INSERT OR REPLACE INTO adapter_control VALUES(1,'pending',?,?)",
                         (secrets.token_hex(16), json.dumps(routes)))
    return status(store)


def confirm(store, token):
    with store.db:
        if not store.db.execute(
            "UPDATE adapter_control SET state='enabled' WHERE state='pending' AND token=?", (token,)
        ).rowcount:
            raise ValueError("Review the current routes before confirming")
    return status(store)


def disable(store):
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        store.db.execute("DELETE FROM adapter_control")
        store.db.execute("DELETE FROM adapter_streams")
    return status(store)


def _attach(store, route):
    path = Path(route["brief"])
    brief, current = _brief(path)
    if any(route[k] != v for k, v in current.items()):
        raise ValueError("Route changed. Enable and confirm again")
    repo = Path(route["repo"])
    commit = git(repo, "rev-parse", "HEAD").decode("ascii").strip()
    branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD").decode("utf-8").strip()
    if store.db.execute("SELECT 1 FROM tasks WHERE id=?", (route["task"],)).fetchone():
        task = store.task(route["task"])
        if (Path(task["repo"]) != repo or Path(task["config"]) != Path(route["config"])
                or task["check_id"] != brief["check"]):
            raise ValueError("Card is bound to another working copy or check")
    else:
        store.create(brief, path.parent, atomic=True)
    return {k: route[k] for k in ("task", "repo", "log", "provider", "model", "role", "invocation_id")} | {
        "branch": branch, "revision": commit}


def poll(store):
    state, generation, routes = _routes(store)
    if state == "enabled":
        for route in routes:
            with store.db:
                store.db.execute("BEGIN IMMEDIATE")
                if _routes(store)[:2] != (state, generation):
                    break
                row = store.db.execute("SELECT * FROM adapter_streams WHERE log=?", (route["log"],)).fetchone()
                session = json.loads(row["session"]) if row and row["session"] else None
                if session and session["state"] != "started":
                    continue
                stream = mco.Stream(route)
                offset = row["offset"] if row else 0
                for event in stream.events(offset):
                    if not session and event["state"] == "started":
                        session = _attach(store, route)
                    if session:
                        session["state"] = event["state"]
                        if event["state"] != "started":
                            break
                if row and stream.identity and stream.identity != row["identity"]:
                    raise ValueError("Stream replaced. Enable and confirm again")
                if stream.offset != offset:
                    store.db.execute("INSERT OR REPLACE INTO adapter_streams VALUES(?,?,?,?)", (
                        route["log"], stream.identity, stream.offset, json.dumps(session) if session else None))
    return status(store)
