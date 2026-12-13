"""Review records declared by an agent, scoped to one card and fingerprint."""
import json
import os
from pathlib import Path, PureWindowsPath
import re

from check_evidence import diff_for_path, now

ROLES = ("executor", "reviewer", "arbiter")
KINDS = ("review_request", "finding", "fix", "response", "verdict")
VERDICTS = ("pass", "fail", "needs_info")
SEVERITIES = ("low", "medium", "high", "blocking")
WAITING = "Waiting for owner: two review rounds without agreement"


def text(value, label, limit=4000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
        raise ValueError(f"{label} must be a non-empty string of at most {limit} characters")
    return value.strip()


def role(value):
    if value not in ROLES:
        raise ValueError("Choose executor, reviewer or arbiter")
    return value


def identity(client, model, declared_role):
    return text(client, "Client", 120), text(model, "Model", 120), role(declared_role)


def migrate(db, timestamp):
    for sql in (
        """CREATE TABLE review_clients (
            session TEXT NOT NULL, client TEXT NOT NULL, model TEXT NOT NULL, role TEXT NOT NULL,
            last_seen TEXT NOT NULL, connected INTEGER NOT NULL, pid INTEGER NOT NULL,
            PRIMARY KEY(session,client))""",
        """CREATE TABLE review_messages (
            id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id),
            criterion TEXT, fingerprint TEXT NOT NULL, kind TEXT NOT NULL, client TEXT NOT NULL,
            model TEXT NOT NULL, role TEXT NOT NULL, at TEXT NOT NULL, detail TEXT NOT NULL)""",
        "CREATE INDEX review_messages_task ON review_messages(task,id)",
        """CREATE TABLE review_run_roles (
            run INTEGER PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
            role TEXT NOT NULL, fingerprint TEXT)""",
        """CREATE TABLE review_variants (
            id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id), label TEXT NOT NULL,
            revision TEXT NOT NULL, fingerprint TEXT NOT NULL, at TEXT NOT NULL, detail TEXT NOT NULL,
            UNIQUE(task,fingerprint))""",
    ):
        db.execute(sql)


def contact(db, session, actor, connected=True):
    with db:
        db.execute("""INSERT INTO review_clients VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(session,client) DO UPDATE SET model=excluded.model,role=excluded.role,
            last_seen=excluded.last_seen,connected=excluded.connected,pid=excluded.pid""",
                   (session, *actor, now(), int(connected), os.getpid()))


def record(db, task, criterion, fingerprint, kind, actor, detail):
    return db.execute("""INSERT INTO review_messages
        (task,criterion,fingerprint,kind,client,model,role,at,detail) VALUES (?,?,?,?,?,?,?,?,?)""",
        (task, criterion, fingerprint, kind, *actor, now(), json.dumps(detail, ensure_ascii=False))).lastrowid


def assign_run(db, task, run, fingerprint, declared_role):
    if not db.execute("SELECT 1 FROM runs WHERE task=? AND id=?", (task, run)).fetchone():
        raise ValueError("The log belongs to a different card")
    db.execute("INSERT OR IGNORE INTO review_run_roles VALUES (?,?,?)", (run, role(declared_role), fingerprint))


def messages(db, task, fingerprint, after=0, limit=300):
    result = []
    for row in db.execute("""SELECT * FROM (
        SELECT * FROM review_messages WHERE task=? AND id>? ORDER BY id DESC LIMIT ?
        ) ORDER BY id""", (task, after, limit)):
        detail = json.loads(row["detail"])
        result.append({**dict(row), "detail": detail,
                       "current": row["fingerprint"] == fingerprint and detail.get("submitted_current", True),
                       "declared": True})
    return result


def anchor(value):
    if not isinstance(value, dict) or set(value) not in ({"test"}, {"file", "line"}, {"file", "line", "side"}):
        raise ValueError("A reference uses exactly {\"test\":\"test_name\"} or {\"file\":\"path\",\"line\":17} with optional \"side\"")
    if "test" in value:
        return {"test": text(value["test"], "Test", 400)}
    path = text(value["file"], "Diff file", 500)
    line, side = value["line"], value.get("side", "new")
    if (PureWindowsPath(path).anchor or "\\" in path or any(part in {"", ".", ".."} for part in path.split("/"))
            or type(line) is not int or not 0 < line <= 10_000_000 or side not in {"old", "new"}):
        raise ValueError("Invalid diff file, line or side")
    return {"file": path, "line": line, "side": side}


def submit(app, task, fingerprint, actor, data):
    kind = data.get("kind", "verdict")
    if kind not in KINDS:
        raise ValueError("Unknown review message type")
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise ValueError("Use the fingerprint returned by get_card")
    authorized = {"review_request": {"executor"}, "finding": {"reviewer", "arbiter"},
                  "fix": {"executor"}, "response": set(ROLES), "verdict": {"reviewer", "arbiter"}}
    if actor[2] not in authorized[kind]:
        raise ValueError(f"The {actor[2]} role cannot submit {kind}")
    detail = {"body": text(data.get("body"), "Review message")}
    criterion = text(data.get("criterion"), "Criterion", 120)
    if not any(item["id"] == criterion for item in app.criteria(task)):
        raise ValueError("Criterion not found")
    supplied = data.get("references", [])
    allowed = {"kind", "criterion", "verdict", "body", "references", "severity", "reproduction", "reply_to"}
    if set(data) - allowed or not isinstance(supplied, list) or len(supplied) > 8:
        raise ValueError("Invalid review fields or too many references")
    detail["references"] = [anchor(value) for value in supplied]
    if kind == "verdict":
        if data.get("verdict") not in VERDICTS or not supplied:
            raise ValueError("A verdict requires pass, fail or needs_info and a test or diff reference")
        detail["verdict"] = data["verdict"]
    if kind == "finding":
        if not any("file" in item for item in detail["references"]) or data.get("severity") not in SEVERITIES:
            raise ValueError("A finding needs a diff location and severity")
        detail["severity"] = data["severity"]
    if kind in {"finding", "verdict"}:
        detail["reproduction"] = text(data.get("reproduction"), "Reproduction")
    with app.db:
        app.db.execute("BEGIN IMMEDIATE")
        report = app.snapshot(task)
        current = report["fingerprint"] == fingerprint
        detail["submitted_current"] = current
        if current and kind in {"finding", "verdict"}:
            if any(ref.get("file") not in report["files"] for ref in detail["references"] if "file" in ref):
                raise ValueError("The referenced file is absent from this diff")
        if kind in {"fix", "response"}:
            reply = data.get("reply_to")
            if type(reply) is not int:
                raise ValueError("Use an existing review message ID")
            row = app.db.execute("SELECT * FROM review_messages WHERE task=? AND id=?", (task, reply)).fetchone()
            if not row or row["criterion"] != criterion:
                raise ValueError("Reply does not match the card and criterion")
            if kind == "fix" and (row["kind"] != "finding" or row["role"] != "reviewer" or row["fingerprint"] == fingerprint
                                  or not json.loads(row["detail"]).get("submitted_current", True)):
                raise ValueError("A fix must reference a reviewer finding on an earlier version")
            detail["reply_to"] = reply
            detail["revision"] = fingerprint
        message = record(app.db, task, criterion, fingerprint, kind, actor, detail)
    return {"id": message, "current": current}


def review_state(db, task, fingerprint):
    entries = messages(db, task, fingerprint, limit=10000)
    by_id = {row["id"]: row for row in entries}
    rounds = {}
    current = {}
    for row in entries:
        criterion = row["criterion"]
        if (row["kind"] == "fix" and row["detail"].get("submitted_current", True)
                and (finding := by_id.get(row["detail"].get("reply_to"))) is not None):
            rounds.setdefault(criterion, set()).add(finding["fingerprint"])
        if row["kind"] == "verdict" and row["current"] and row["role"] == "reviewer":
            current[criterion] = row["detail"]["verdict"]
    waiting = sorted(name for name, revisions in rounds.items() if len(revisions) >= 2 and current.get(name) != "pass")
    return {"rounds": {key: len(items) for key, items in rounds.items()}, "waiting": waiting,
            "message": WAITING if waiting else None}


def card_view(app, report, actor):
    task, fingerprint = report["task"], report["fingerprint"]
    visible = messages(app.db, task["id"], fingerprint, limit=80)
    verdict = app.db.execute("""SELECT 1 FROM review_messages WHERE task=? AND fingerprint=?
         AND role='reviewer' AND kind='verdict' AND client=? AND model=?
         AND COALESCE(json_extract(detail,'$.submitted_current'),1)=1 LIMIT 1""",
         (task["id"], fingerprint, actor[0], actor[1])).fetchone()
    blind = actor[2] == "reviewer" and verdict is None
    repo = Path(task["repo"])
    diffs = []
    remaining = 60_000
    for filename in report["files"][:24]:
        if remaining <= 0:
            break
        data = diff_for_path(repo, task["base"], filename)[:remaining]
        diffs.append({"file": filename, "diff": data})
        remaining -= len(data)
    card = {"id": task["id"], "goal": task["goal"], "fingerprint": fingerprint,
            "closed": report["closed"], "criteria": report["criteria"], "diff": diffs,
            "diff_truncated": remaining <= 0 or len(report["files"]) > 24, "blind": blind}
    import card_guidance
    card["next"] = card_guidance.explain(report)
    if not blind:
        card["review"] = visible
        card["executor_notes"] = [{key: row[key] for key in ("id", "executor", "final_message")}
                                  for row in report["runs"][-15:] if row.get("role", "executor") == "executor"]
    return card
