"""Portable, escaped card evidence. No log bodies or configuration paths."""
from html import escape
import json
from pathlib import Path

import cost_report
import history_chain


def export(app, task):
    db = app.db
    with db:
        db.execute("BEGIN")
        chain = history_chain.verify(db, task)
        report = app.snapshot(task)
        fingerprint = report["fingerprint"]
        head = db.execute("SELECT head FROM manifests WHERE fingerprint=?", (fingerprint,)).fetchone()
        if not head:
            from check_evidence import head_revision
            head = [head_revision(Path(report["task"]["repo"]))]
        if report["closed"]:
            for row in report["criteria"]:
                if row["state"] == "protected" and not row.get("acceptance_note"):
                    row["label_state"] = "accepted after manual review"
        return {
            "schema": 1, "task": task, "goal": report["task"]["goal"],
            "accepted": report["closed"], "commit": head[0], "fingerprint": fingerprint,
            "criteria": report["criteria"], "review": [dict(row) for row in db.execute(
                "SELECT * FROM review_messages WHERE task=? ORDER BY id", (task,))],
            "risk": report.get("risk"), "budget": report.get("budget"),
            "roles": cost_report.report(db, "role", task_id=task)["rows"],
            "decisions": report["decisions"], "history": chain["verified"][task],
            "notes": chain["notes"],
        }


def verify(app, path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("task"), str):
        raise ValueError("Invalid certificate")
    if history_chain.digest(data) != history_chain.digest(export(app, data["task"])):
        raise ValueError("Certificate differs from the current card or its history")
    return "Certificate verified"


def render(data, fmt):
    def pretty(value):
        return json.dumps(value, ensure_ascii=False, indent=2)

    if fmt == "json":
        return pretty(data)
    label = "Accepted" if data["accepted"] else "Open"
    title = f"{data['task']} · {label}"
    blocks = [(row["id"] + " · " + row["label_state"], row["label"], row)
              for row in data["criteria"]]
    blocks.extend((key.title(), "", data[key]) for key in
                  ("decisions", "review", "risk", "budget", "roles", "notes") if data[key])
    if fmt == "md":
        # Indented code also keeps arbitrary Markdown in evidence inert.
        def literal(value):
            return "\n".join("    " + s for s in value.splitlines())
        return "\n\n".join(["# AD Build Log", literal(title + "\n" + data["goal"]),
            literal(data["commit"] + "\n" + data["fingerprint"] + "\n" + data["history"]),
            *(literal(name + "\n" + text + "\n" + pretty(body)) for name, text, body in blocks)])
    if fmt != "html":
        raise ValueError("Unknown certificate format")
    sections = "".join(f"<section><h2>{escape(name)}</h2><p>{escape(text)}</p>"
                       f"<details><summary>Evidence and details</summary><pre>{escape(pretty(body))}"
                       "</pre></details></section>" for name, text, body in blocks)
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>{escape(title)}</title><style>
body{{max-width:820px;margin:4vw auto;padding:0 4vw;background:#f4f7fa;color:#12314a;
font:17px/1.5 system-ui;overflow-wrap:anywhere}}section{{background:white;padding:16px 22px;
margin:12px 0;border-left:4px solid #04786b}}h2,p{{margin:0 0 8px}}h2{{font-size:19px}}
pre{{white-space:pre-wrap;font-size:14px}}summary,b{{color:#04675c}}summary{{cursor:pointer}}
</style><body><b>AD BUILD LOG / ACCEPTANCE CERTIFICATE</b><h1>{escape(title)}</h1>
<p>{escape(data['goal'])}</p><pre>Commit       {escape(data['commit'])}
Fingerprint  {data['fingerprint']}
History      {data['history']}</pre>{sections}</body></html>"""
