"""Explicit repair records scoped to a project's registered checkout."""
from collections import Counter, defaultdict
from decimal import Decimal
import json

from cost_report import request_rows
from review_sources import digest, text
from usage import estimate, read_prices


def record(app, task, current, data):
    from investigation import save
    event = data["event"]
    if event not in ("return", "rejected", "repair", "void"):
        raise ValueError("Choose return, rejected, repair or void")
    ref = text(data["ref"], 100)
    reason = text(data["reason"], 120)
    run = data.get("run")
    if run is not None and (event != "repair" or type(run) is not int or not 0 < run < 2**63 or
            not app.db.execute("""SELECT 1 FROM runs WHERE id=? AND task=?
                AND status NOT IN ('running','following','duplicate')""", (run, task)).fetchone()):
        raise ValueError("Use a finished run from this card for a repair")
    body = dict(label=f"{event} · {ref}", event=event, reason=reason, ref=ref, run=run,
                session=digest(["repair", task, ref]), findings=[])
    return save(app, task, "repair", current, body)


def project(db, task):
    with db:
        db.execute("BEGIN")
        row = db.execute("SELECT repo FROM tasks WHERE id=?", (task,)).fetchone()
        if not row:
            raise ValueError("Unknown card")
        repo = row[0]
        events = {}
        for entry in db.execute("""SELECT o.task,o.body FROM observations o
                JOIN tasks t ON t.id=o.task WHERE t.repo=? AND o.kind='repair' ORDER BY o.id""", (repo,)):
            body = json.loads(entry["body"])
            events[entry["task"], body["ref"]] = body
        counts, causes = Counter(), Counter()
        ids = set()
        unlinked = 0
        for body in events.values():
            if body["event"] == "void":
                continue
            counts[body["event"]] += 1
            causes[body["reason"]] += 1
            if body["event"] == "repair":
                if body["run"]:
                    ids.add(body["run"])
                else:
                    unlinked += 1
        checks = dict(db.execute("""SELECT r.category,count(DISTINCT a.id)
            FROM review_reasons r JOIN attempts a ON a.id=r.attempt JOIN tasks t ON t.id=a.task
            WHERE t.repo=? GROUP BY r.category ORDER BY 2 DESC,1""", (repo,)))
        paid = defaultdict(Decimal)
        estimated = Decimal(0)
        unknown = included = 0
        for ident in sorted(ids):
            run = db.execute("""SELECT r.*,t.config,s.data AS live FROM runs r JOIN tasks t ON r.task=t.id
                    LEFT JOIN run_session_usage s ON s.run=r.id
                    WHERE r.id=? AND t.repo=? AND r.status NOT IN ('duplicate','running','following')""",
                    (ident,repo)).fetchone()
            if run is None:
                unknown += 1
                continue
            prices = read_prices(run["config"], run["executor"])[0]
            rows = list(request_rows(db,run))
            if not rows:
                unknown += 1
            for item in rows:
                if item["amounts"]:
                    for currency, amount in item["amounts"].items():
                        paid[currency] += Decimal(amount)
                elif item["included"]:
                    included += 1
                elif item.get("can_estimate", True) and (quote := estimate(item["tokens"], prices)) is not None:
                    estimated += quote
                else:
                    unknown += 1
        return dict(cards=db.execute("SELECT count(*) FROM tasks WHERE repo=?", (repo,)).fetchone()[0],
                    returns=counts["return"], rejected_hypotheses=counts["rejected"],
                    repairs=counts["repair"], unlinked_repairs=unlinked, distinct_runs=len(ids),
                    recorded={k:str(v) for k,v in sorted(paid.items())}, estimated_usd=str(estimated),
                    included=included, unknown_prices=unknown, reasons=dict(causes.most_common()),
                    checks_by_reason=checks)
