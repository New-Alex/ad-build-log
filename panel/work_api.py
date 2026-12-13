"""Read and modify the review workspace without sending the whole card per event."""
import json

import agent_log
import collaboration
import panel_feed
import review_variants
from cost_report import report as grouped_cost


def run_versions(app, task):
    output = []
    for row in app.db.execute("""SELECT r.id,r.executor,r.status,r.usage,r.finished,r.final_message,
        s.data AS live,COALESCE(rr.role,'executor') AS role FROM runs r
        LEFT JOIN review_run_roles rr ON rr.run=r.id LEFT JOIN run_session_usage s ON s.run=r.id
        WHERE r.task=? AND r.status!='duplicate' ORDER BY r.id DESC LIMIT 12""", (task,)):
        run = dict(row)
        run["usage"] = json.loads(run["usage"]) if run["usage"] else None
        run["live"] = json.loads(run["live"]) if run["live"] else None
        output.append(run)
    return output


def check_view(report):
    latest = report["attempts"][-1] if report["attempts"] else None
    return {"fingerprint": report["fingerprint"], "files": report["files"], "attempt": latest,
            "waiting": report["collaboration"], "closed": report["closed"], "criteria": [
                {"id": item["id"], "label": item["label"], "state": item["state"],
                 "reason": item["reason"], "proof": (item["evidence"] or {}).get("details", {}).get("proof")}
                for item in report["criteria"]]}


def read(app, path, query):
    task = query["task"]
    app.task(task)
    if path == "run":
        runs = run_versions(app, task)
        return {"runs": runs, "roles": grouped_cost(app.db, "role", task_id=task)["rows"]}
    if path == "log":
        run, after = int(query["run"]), max(0, int(query.get("after", "0")))
        if not app.db.execute("SELECT 1 FROM runs WHERE task=? AND id=?", (task, run)).fetchone():
            raise ValueError("Run not found on this card")
        after = app.db.execute("SELECT MAX(COALESCE((SELECT MAX(seq) FROM run_events WHERE run=?),0)-60,?)",
                               (run, after)).fetchone()[0]
        return list(reversed(agent_log.events(app, run, after))) if query.get("reverse") else agent_log.events(app, run, after)
    if path == "check":
        return check_view(app.status(task))
    if path == "review":
        fingerprint = query["fingerprint"]
        return {"messages": collaboration.messages(app.db, task, fingerprint),
                "waiting": collaboration.review_state(app.db, task, fingerprint)}
    if path == "variant":
        return review_variants.list_variants(app.db, task)
    if path == "cursor":
        return {"cursor": panel_feed.cursor(app.db, task)}
    if path == "changes":
        return panel_feed.since(app.db, task, max(0, int(query.get("after", "0"))))
    return None
