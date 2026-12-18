"""Local evidence timeline. Observations are advisory, never acceptance decisions."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from check_evidence import fingerprint_details, head_revision, diff_for_path, protected_names
from review_sources import digest, finding, github, inputs, merge, text


LIMIT = 2_000_000


def save(app, task, kind, fingerprint, body):
    raw = json.dumps(body, sort_keys=True, ensure_ascii=False)
    if len(raw.encode()) > LIMIT:
        raise ValueError("Review larger than 2 MB. Narrow the selection")
    with app.db:
        app.db.execute("BEGIN IMMEDIATE")
        stream = body.get("url") or body.get("session")
        key = digest(body)
        if stream:
            # A force push back to A after B is a new observation.
            prior = app.db.execute("""SELECT id,body,fingerprint FROM observations
                WHERE task=? AND kind=? AND coalesce(json_extract(body,'$.url'),json_extract(body,'$.session'))=?
                ORDER BY id DESC LIMIT 1""", (task, kind, stream)).fetchone()
            if prior and prior["body"] == raw and prior["fingerprint"] == fingerprint:
                return prior["id"]
            key = digest([body, prior["id"] if prior else None])
        app.db.execute("""INSERT OR IGNORE INTO observations(task,kind,fingerprint,digest,body)
                       VALUES (?,?,?,?,?)""", (task, kind, fingerprint, key, raw))
        return app.db.execute("""SELECT id FROM observations WHERE task=? AND kind=?
                              AND fingerprint=? AND digest=?""", (task, kind, fingerprint, key)).fetchone()[0]


def patches(repo, base, paths):
    result, remaining = [], 600000
    for name in paths:
        if remaining <= 0 or len(result) >= 100:
            result.append({"file": "Additional files omitted", "text": "", "partial": True})
            break
        path = repo / name
        if path.is_symlink() or not path.resolve().is_relative_to(repo):
            raise ValueError("Unexpected file location")
        patch = diff_for_path(repo, base, name).encode("utf8")
        result.append({"file": name, "text": patch[:remaining].decode("utf8", "replace"),
                       "partial": len(patch) > remaining})
        remaining -= len(patch)
    return result


def snapshot(app, report, label):
    task = report["task"]
    repo = Path(task["repo"])
    head = head_revision(repo)
    changes = patches(repo, task["base"], report["files"])
    current, end, files = fingerprint_details(repo, report["check"])
    if current != report["fingerprint"] or head != end:
        raise ValueError("Files changed while collecting evidence. Capture again")
    with app.db:
        app.remember_manifest(current, head, report["check"], files)
    body = dict(head=head, base=task["base"], label=text(label, 100), patches=changes)
    return save(app, task["id"], "snapshot", current, body)


def test_inputs(records, config, patterns):
    manifest = dict(records)
    protected = set(protected_names(manifest, patterns))
    files = [(n, h) for n, h in manifest.items()
             if n in protected or Path(n).name.startswith("test") or n.endswith(("_test.py", "_test.go")) or
             ".test." in n or ".spec." in n or "tests" in n.split("/") or
             Path(n).name in {"conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"}]
    return digest([files, config])


def validate_repeat(app, task, attempt, records, check):
    if type(attempt) is not int:
        raise ValueError("Select an attempt to repeat")
    row = app.db.execute("""SELECT m.files,m.check_json FROM attempts a JOIN manifests m
           ON a.before=m.fingerprint WHERE a.task=? AND a.id=? AND a.status='completed'""",
                         (task, attempt)).fetchone()
    if not row:
        raise ValueError("Choose a completed attempt from this card")
    patterns = app.protection_patterns(task)
    previous = test_inputs(json.loads(row["files"]), row["check_json"], patterns)
    if previous != test_inputs(records, json.dumps(check, sort_keys=True), patterns):
        raise ValueError("Test inputs or command changed. Review them and start a new check")


def attempts(app, task):
    rows = app.db.execute("""SELECT a.id,a.status,a.before,a.exit_code,e.criterion,e.details,e.passed,
        m.head,m.files,m.check_json FROM attempts a JOIN evidence e ON e.attempt=a.id
        JOIN manifests m ON m.fingerprint=a.before WHERE a.task=? ORDER BY a.id,e.criterion""", (task,))
    result = []
    last = None
    patterns = app.protection_patterns(task)
    for row in rows:
        if last != row["id"]:
            last = row["id"]
            environment = test_inputs(json.loads(row["files"]), row["check_json"], patterns)
        detail = json.loads(row["details"])
        result.append(dict(attempt=last, criterion=row["criterion"], fingerprint=row["before"],
                           head=row["head"], exit=row["exit_code"], status=row["status"],
                           result=detail.get("status") or detail.get("reason") or "no test result",
                           test=detail.get("test"), location=detail.get("location"),
                           inputs=digest([environment, detail.get("test")]),
                           passed=bool(row["passed"]), base=detail.get("base", {}).get("status")))
    return result


def comparisons(timeline):
    """Pair consecutive results only. A change of test inputs prevents a fix claim."""
    previous, changes = {}, {}
    for entry in timeline:
        key = entry["criterion"]
        prior = previous.get(key)
        previous[key] = entry
        if not prior or not entry["test"]:
            continue
        if entry["inputs"] != prior["inputs"]:
            message = "Test or configuration changed. Review before comparing"
        elif not all(r["status"] == "completed" for r in (prior, entry)):
            message = "Run incomplete"
        elif prior["result"] == "FAIL" and entry["result"] == "ok":
            message = "Failure followed by a pass. Check the original cause and any manual gates"
        elif prior["result"] == "ok" and entry["result"] == "FAIL":
            message = "Possible regression. Repeat the failure"
        else:
            message = "No verified transition"
        changes[key] = dict(criterion=key, before=prior["attempt"], after=entry["attempt"], message=message)
    return list(changes.values())


def signals(app, report):
    for run in report["runs"]:
        source = f"Run {run['id']}"
        if run["status"] == "incomplete":
            yield finding("incomplete", "No final event", source, state="signal")
        elif run["status"] == "following":
            yield finding("waiting", "Waiting for a final event", source, state="signal")
        events = app.db.execute("""SELECT type,text FROM run_events WHERE run=?
                                ORDER BY seq DESC LIMIT 12""", (run["id"],)).fetchall()
        for kind, value in events:
            if kind == "command" and " → exit code " in value and value.rsplit(" → exit code ", 1)[1] not in ("0", "?"):
                yield finding("command", "A recent command returned a nonzero exit code", source, state="signal")
                break


def view(app, report):
    task = report["task"]["id"]
    current = report["fingerprint"]
    rows = []
    comparison = report.get("test_comparison") or {}
    for name in comparison.get("run_failures") or []:
        if not any(c["test"] and (name == c["test"] or name.endswith("." + c["test"]))
                   and c["state"] == "failed" for c in report["criteria"]):
            rows.append(finding("suite", "Failed in the latest run", "Test runner", state="failed", test=name))
    for c in report["criteria"]:
        if c["state"] == "confirmed":
            continue
        details = (c["evidence"] or {}).get("details", {})
        path, _, line = (details.get("location") or "").rpartition(":")
        rows.append(finding(c["id"], (c["reason"] or c["label"])[:2000],
                            "Card", path, int(line) if line.isdecimal() else None, c["state"], c["test"]))
    rows.extend(signals(app, report))
    history, latest = [], set()
    local_head = head_revision(Path(report["task"]["repo"]))
    for record in app.db.execute("""SELECT id,kind,created,fingerprint,body FROM observations
                                WHERE task=? ORDER BY id DESC LIMIT 100""", (task,)):
        item = dict(record)
        body = json.loads(item.pop("body"))
        item["stale"] = item["fingerprint"] != current
        if item["kind"] == "snapshot":
            item.update(label=body["label"], head=body["head"])
        elif item["kind"] == "github":
            key = body["url"]
            item.update(label=key, head=body.get("head"))
            item["other_head"] = bool(body.get("head") and body["head"] != local_head)
            item["stale"] |= key in latest
            latest.add(key)
            if not item["stale"]:
                for msg in body["warnings"]:
                    rows.append(finding("github", msg[:2000], "GitHub", state="signal"))
                if item["other_head"]:
                    rows.append(finding("revision", "PR head differs from local HEAD. Inspect the saved PR separately",
                                        key, state="signal"))
                    history.append(item)
                    continue
                for review in body.get("comments", []) + body.get("reviews", []):
                    if review["text"].strip() and not review["stale"]:
                        rows.append(finding("review", review["text"], "GitHub", review["file"], review["line"]))
                for check in body.get("checks", []) + body.get("statuses", []):
                    if check["result"] != "success" or check["stale"]:
                        rows.append(finding("ci", f"{check['name']} · {check['result']}", "GitHub", state="signal"))
        else:
            item["label"] = body["label"]
            if stream := body.get("session"):
                item["stale"] |= stream in latest
                latest.add(stream)
            if not item["stale"]:
                rows.extend(body["findings"])
        history.append(item)
    last = report["attempts"][-1] if report["attempts"] else None
    risk = report.get("risk") or {}
    clean = bool(last and last["status"] == "completed" and last["exit_code"] == 0
                 and last["before"] == last["after"] == current and not risk.get("policy_blocker")
                 and not (report.get("test_comparison") or {}).get("run_failures")
                 and all(c["state"] == "confirmed" for c in report["criteria"]))
    from ad_build_log import __version__
    timeline = attempts(app, task)
    return dict(task=task, version=__version__, platform=sys.platform, fingerprint=current,
                clean=clean, policy_ready=bool(risk.get("ready")), head=local_head, base=report["task"]["base"], observations=history,
                findings=merge(rows), attempts=timeline, comparisons=comparisons(timeline),
                criteria=[{k: c[k] for k in ("id", "label", "state", "test")} for c in report["criteria"]])


def action(app, data):
    task, op = text(data["task"]), data.get("action", "show")
    if op == "project":
        from repair_report import project
        return project(app.db, task)
    if op == "detail":
        row = app.db.execute("SELECT body FROM observations WHERE task=? AND id=?", (task, data["id"])).fetchone()
        if not row:
            raise ValueError("Missing observation")
        return json.loads(row[0])
    report = app.status(task)
    current = report["fingerprint"]
    if data.get("expected", current) != current:
        raise ValueError("Files changed. Refresh before recording this observation")
    if op == "record":
        from repair_report import record
        record(app, task, current, data)
    elif op == "snapshot":
        snapshot(app, report, data.get("label") or "Working copy")
    elif op == "import":
        from pairs import parse
        if "raw" in data:
            payload = parse(data["raw"])
            if isinstance(payload, list):
                payload = {"ruff": payload}
        else:
            payload = data["payload"]
        if isinstance(payload, dict) and "client_case" in payload:
            from client_cases import replay
            result = replay(payload)
            label = result["case"] + " · " + payload["before"]["origin"]
            save(app, task, "review", current, dict(label=label, replay=result,
                 findings=[finding("client", result["status"], label, state="signal")]))
            return view(app, report)
        if isinstance(payload, dict) and "cases" in payload:
            from pairs import compare
            result = compare(payload)
            label = result["title"][:120]
            save(app, task, "review", current, dict(label=label, comparison=json.dumps(result, indent=2),
                 input_hash=digest(payload), findings=[finding("comparison", result["status"], label, state="signal")]))
            return view(app, report)
        rows = list(inputs(payload))
        label = text(payload.get("source", "Ruff"), 120)
        session = None
        if "events" in payload:
            session = digest([label, text(payload["session"], 200)])
        if "ruff" in payload:
            session = digest(["ruff", label])
        save(app, task, "review", current, {"label": label, "session": session,
                                           "findings": rows, "input_hash": digest(payload)})
    elif op == "github":
        remote = github(data["url"])
        save(app, task, "github", current, remote)
    elif op == "replay":
        if data.get("trusted") is not True:
            raise ValueError("Confirm a trusted local checkout and configured check")
        app.execute(app.prepare(task, repeat=data.get("attempt")))
    elif op != "show":
        raise ValueError("Unknown investigation action")
    return view(app, app.status(task) if op != "show" else report)


def main(argv):
    from acceptance import Acceptance
    parser = argparse.ArgumentParser(prog="ad-build-log investigate")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("task")
    parser.add_argument("action", choices=("show", "snapshot", "detail", "import", "github", "replay",
                                           "project", "record"), nargs="?", default="show")
    parser.add_argument("--event", choices=("repair","return","rejected","void"))
    parser.add_argument("--run", type=int)
    parser.add_argument("--ref")
    parser.add_argument("--reason")
    parser.add_argument("--label")
    parser.add_argument("--id", type=int)
    parser.add_argument("--attempt", type=int, help="require matching test inputs from a completed attempt")
    parser.add_argument("--file", type=Path)
    parser.add_argument("--url")
    parser.add_argument("--trusted", action="store_true")
    args = parser.parse_args(argv)
    try:
        args.db.resolve(strict=True)
        app = Acceptance(args.db)
        with closing(app.db):
            data = vars(args)
            if args.action == "import":
                if not args.file or args.file.stat().st_size > LIMIT:
                    raise ValueError("Choose a JSON file up to 2 MB")
                from pairs import parse
                payload = parse(args.file.read_text(encoding="utf-8-sig"))
                data["payload"] = {"ruff": payload} if isinstance(payload, list) else payload
            result = action(app, data)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if args.action == "replay" and not result["clean"]:
                return 1
    except (KeyError, ValueError, TypeError, sqlite3.Error, OSError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        return 2
    return 0
