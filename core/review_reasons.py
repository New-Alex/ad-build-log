"""Record why evidence needs review and summarize the recorded history."""

from datetime import date
from proof_checks import reasons as proof_reasons



FAILURES = {"test_passes_on_base", "failed"}


def date_bound(value):
    if value is None:
        return None
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise ValueError("Use YYYY-MM-DD for the review period")


def categories(passed, details, protected, comparison):
    base = details.get("base", {})
    if not passed:
        return {**proof_reasons(details), "test_passes_on_base" if base.get("status") == "ok" else "failed":
                details.get("reason") or details.get("message")}
    reasons = proof_reasons(details)
    if protected:
        reasons["test_files_changed"] = ", ".join(protected)
    if base.get("status") == "unavailable":
        reasons["base_unavailable"] = base["reason"]
    for key, category in (("missing", "tests_missing"), ("newly_skipped", "tests_skipped")):
        if comparison.get(key):
            reasons[category] = ", ".join(comparison[key])
    if (problem := comparison.get("base_problem")) and problem != base.get("diagnostic", base.get("import_error")):
        reasons["base_list_unavailable"] = problem
    if comparison.get("current_problem"):
        reasons["other"] = comparison["current_problem"]
    return reasons


def record_decision(db, decision, criteria, comparison, *, accepted_with_failures=False):
    rows = []
    for criterion in criteria:
        categories_for_decision = dict(criterion.get("risk_reasons", {}))
        if accepted_with_failures:
            categories_for_decision["run_failures"] = None
        if criterion["state"] == "protected":
            protected = categories(True, criterion["evidence"]["details"], criterion["protected_files"], comparison or {})
            categories_for_decision.update(protected or {"other": None})
        rows.extend((decision, criterion["id"], category) for category in categories_for_decision)
    db.executemany("INSERT INTO decision_review_reasons VALUES (?,?,?)", rows)


def stats(db, since=None, until=None):
    since, until = date_bound(since), date_bound(until)
    if since and until and since > until:
        raise ValueError("The start date must be on or before the end date")
    args = since, since, until, until
    period = """a.status='completed' AND (? IS NULL OR substr(a.finished,1,10)>=?)
                  AND (? IS NULL OR substr(a.finished,1,10)<=?)"""
    recorded_from = db.execute("SELECT recorded_from FROM review_reason_history WHERE id=1").fetchone()[0]
    unrecorded = db.execute(f"""
        SELECT count(*) FROM attempts a
        LEFT JOIN review_reason_checks c ON c.attempt=a.id
        WHERE {period} AND c.attempt IS NULL
    """, args).fetchone()[0]
    result = {"manual": {}, "failures": {}, "unrecorded_attempts": unrecorded,
              "not_recorded_before": recorded_from if unrecorded else None,
              "coverage_note": (f"Reasons not recorded before {recorded_from[:10]}" if unrecorded else None)}
    rows = db.execute(f"""
        WITH scoped AS (SELECT a.* FROM attempts a WHERE {period})
        SELECT r.category, a.task, a.id AS attempt, a.finished, NULL AS decision
        FROM scoped a JOIN review_reasons r ON r.attempt=a.id
        UNION ALL
        SELECT r.category, a.task, NULL, a.finished, d.id
        FROM scoped a JOIN decisions d ON d.attempt=a.id
        JOIN decision_review_reasons r ON r.decision=d.id
        ORDER BY finished, attempt, category
    """, args)
    counts = {}
    for row in rows:
        category = row["category"]
        cards, checks, accepted = counts.setdefault(category, ({}, set(), set()))
        cards[row["task"]] = None
        if row["attempt"] is not None:
            checks.add(row["attempt"])
        if row["decision"] is not None:
            accepted.add(row["decision"])
    for category, (cards, checks, accepted) in sorted(counts.items()):
        group = "failures" if category in FAILURES else "manual"
        result[group][category] = {"cards": len(cards), "checks": len(checks),
                                   "accepted_manually": len(accepted),
                                   "example_cards": list(cards)[:5]}
    return result
