"""Versioned comparison snapshots built from the card's recorded evidence."""
import json

from check_evidence import now
from collaboration import text
from cost_report import report as cost_report
from risk import manual


def capture(app, task, label, expected):
    label = text(label, "Variant label", 100)
    with app.db:
        app.db.execute("BEGIN IMMEDIATE")
        snapshot = app.snapshot(task)
        fingerprint = snapshot["fingerprint"]
        if fingerprint != expected or snapshot["tree_blocker"]:
            raise ValueError("The revision or check status changed; refresh before capturing")
        manifest = app.db.execute("SELECT head FROM manifests WHERE fingerprint=?", (fingerprint,)).fetchone()
        if not manifest:
            raise ValueError("Run a check on this revision before capturing it")
        latest = snapshot["attempts"][-1] if snapshot["attempts"] else None
        if not latest or latest["status"] != "completed" or latest["after"] != fingerprint:
            raise ValueError("Run a completed check on this revision before capturing it")
        review = snapshot.get("collaboration", {}).get("waiting", [])
        items = snapshot["criteria"]
        data = {"attempt": latest["id"], "confirmed": [row["id"] for row in items if row["state"] == "confirmed"],
                "criteria": len(items), "manual_steps": sum(manual(row) for row in items) + 1,
                "manual_steps_basis": "criterion marks plus the owner's decision",
                "reasons": [{"criterion": row["id"], "reason": row["reason"] or "Owner review required"}
                            for row in items if row["state"] != "confirmed" or manual(row)],
                "waiting": review, "proof": [
                    {"criterion": row["id"], **row["evidence"]["details"]["proof"]}
                    for row in items if row["evidence"] and row["evidence"]["details"].get("proof")],
                "usage": cost_report(app.db, "role", task_id=task, fingerprint=fingerprint)["rows"]}
        app.db.execute("""INSERT INTO review_variants(task,label,revision,fingerprint,at,detail) VALUES (?,?,?,?,?,?)
            ON CONFLICT(task,fingerprint) DO UPDATE SET label=excluded.label,at=excluded.at,detail=excluded.detail""",
            (task, label, manifest["head"], fingerprint, now(), json.dumps(data, ensure_ascii=False)))
    return list_variants(app.db, task)


def list_variants(db, task):
    return [{**dict(row), "detail": json.loads(row["detail"])}
            for row in db.execute("SELECT * FROM review_variants WHERE task=? ORDER BY id DESC LIMIT 50", (task,))]
