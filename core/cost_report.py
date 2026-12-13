"""Cost of verified results by decision date and request observation date."""

from collections import defaultdict
import csv
from datetime import date, datetime, timezone
from decimal import Decimal
from io import StringIO
import json

from review_reasons import date_bound, stats as review_stats
from usage import estimate, read_prices
from usage_ledger import FIELDS, counts, run_detail

GROUPS = ("day", "week", "month", "model", "provider", "executor", "role")
TOKEN_FIELDS = tuple(FIELDS)


def utc_day(value):
    if not value:
        return None
    stamp = datetime.fromisoformat(value)
    return (stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp).date().isoformat()


def period(since, until):
    since, until = date_bound(since), date_bound(until)
    if since and until and since > until:
        raise ValueError("The start date must be on or before the end date")
    return since, until


def in_period(day, since, until):
    return day is not None and (since is None or since <= day) and (until is None or day <= until)


def group_date(day, grouping):
    if grouping == "week":
        year, week, _ = date.fromisoformat(day).isocalendar()
        return f"{year}-W{week:02}"
    return day[:7] if grouping == "month" else day


def group_request(row, grouping, day):
    if grouping in {"executor", "role"}:
        return row[grouping]
    if grouping in {"model", "provider"}:
        return row[grouping] or "Not reported"
    return group_date(day, grouping) if day else "Not reported"


class Total:
    def __init__(self):
        self.tokens = dict.fromkeys(TOKEN_FIELDS, 0)
        self.amounts = defaultdict(Decimal)
        self.requests = 0
        self.unreported = 0

    def add(self, row, prices):
        self.requests += int(row["request"])
        for key, value in row["tokens"].items():
            self.tokens[key] += value
        for currency, amount in row["amounts"].items():
            self.amounts[currency] += Decimal(amount)
        quoted = (estimate(row["tokens"], prices)
                  if row.get("can_estimate", True) and not row["amounts"] and not row["included"] else None)
        if quoted is not None:
            self.amounts["USD"] += quoted
        if row["request"] and (not {"input_tokens", "output_tokens"} <= row["tokens"].keys()
                               or not (row["amounts"] or row["included"] or quoted is not None)):
            self.unreported += 1

    def public(self, divisor=1):
        return {"tokens": {key: value if divisor == 1 else str(Decimal(value) / divisor)
                           for key, value in self.tokens.items()},
                "amounts": {key: str(value / divisor) for key, value in sorted(self.amounts.items())},
                "requests": self.requests, "not_reported": self.unreported}


class Group:
    def __init__(self):
        self.cards = set()
        self.accepted = Total()
        self.observed = Total()
        self.unresolved = Total()

    def public(self, name):
        cards = len(self.cards)
        return {"group": name, "accepted_cards": cards, "accepted_usage": self.accepted.public(),
                "observed_usage": self.observed.public(), "unresolved_usage": self.unresolved.public(),
                "per_accepted_card": self.accepted.public(cards) if cards else None}


def request_rows(db, run):
    total = db.execute("SELECT * FROM usage_requests WHERE run=? AND provider='@run'",
                       (run["id"],)).fetchone()
    detail = run_detail(db, run["id"])
    live = json.loads(run["live"]) if run["live"] else {}
    if live.get("excluded_usage"):
        detail = [row for row in detail if row["receipt"]]
    counts_seen = defaultdict(int)
    paid_token_basis = True
    for row in detail:
        tokens = counts(row)
        if row["charge_amount"] is not None or row["funding"] == "included":
            paid_token_basis &= {"input_tokens", "output_tokens"} <= tokens.keys()
        for key, value in tokens.items():
            counts_seen[key] += value
        yield {"provider": row["provider_label"] or row["provider"], "model": row["model"], "tokens": tokens,
               "day": utc_day(row["observed_at"]), "included": row["funding"] == "included",
               "amounts": {} if row["charge_amount"] is None else {row["charge_currency"]: row["charge_amount"]},
               "request": True}
    if total is None:
        if not detail and not live.get("excluded_usage"):
            yield {"provider": live.get("provider"), "model": live.get("model"), "tokens": {},
                   "day": utc_day(run["finished"] or run["started"]), "amounts": {}, "included": False, "request": True}
        return
    remainder = {key: max(0, value - counts_seen[key]) for key, value in counts(total).items()}
    if not detail and live.get("by_model") and "amounts" in live:
        for group in live["by_model"]:
            yield {"provider": group["provider"], "model": group["model"], "tokens": group["usage"],
                   "day": utc_day(total["observed_at"]), "amounts": group["amounts"], "request": False,
                   "included": bool(group["included"])}
        return
    if any(remainder.values()) or not detail:
        yield {"provider": live.get("provider"), "model": live.get("model"), "tokens": remainder,
               "day": utc_day(total["observed_at"]), "amounts": {}, "included": False,
               "can_estimate": paid_token_basis, "request": not detail}


def report(db, grouping, since=None, until=None, *, task_id=None, fingerprint=None):
    if grouping not in GROUPS:
        raise ValueError("Group by day, week, month, model, provider, executor or role")
    since, until = period(since, until)
    decisions = {row["task"]: utc_day(row["at"]) for row in db.execute(
        "SELECT d.task,d.at FROM decisions d JOIN (SELECT MAX(id) id FROM decisions GROUP BY task) latest USING(id)")}
    accepted = {task: day for task, day in decisions.items() if (task_id is None or task == task_id) and in_period(day, since, until)}
    groups = defaultdict(Group)
    dates = grouping in {"day", "week", "month"}
    if dates:
        for task, day in accepted.items():
            groups[group_date(day, grouping)].cards.add(task)
    prices = {}
    for run in db.execute("""SELECT r.*, t.config, s.data AS live, COALESCE(rr.role,'executor') AS role
                             FROM runs r JOIN tasks t ON t.id=r.task
                             LEFT JOIN review_run_roles rr ON rr.run=r.id
                             LEFT JOIN run_session_usage s ON s.run=r.id
                             WHERE r.status NOT IN ('running','duplicate')
                             AND (? IS NULL OR r.task=?) AND (? IS NULL OR rr.fingerprint=?)
                             ORDER BY r.id""", (task_id, task_id, fingerprint, fingerprint)):
        task = run["task"]
        price_key = (run["config"], run["executor"])
        if price_key not in prices:
            prices[price_key] = read_prices(*price_key)[0]
        for data in request_rows(db, run):
            row = {**data, "executor": run["executor"], "role": run["role"]}
            priced = prices[price_key]
            if task in accepted:
                name = group_request(row, grouping, accepted[task])
                groups[name].cards.add(task)
                groups[name].accepted.add(row, priced)
            if in_period(row["day"], since, until):
                name = group_request(row, grouping, row["day"])
                groups[name].observed.add(row, priced)
                if task not in decisions:
                    groups[name].unresolved.add(row, priced)
    exceeded = {row["task"] for row in db.execute("SELECT task,at FROM budget_events WHERE state='exceeded'")
                if in_period(utc_day(row["at"]), since, until)}
    return {"by": grouping, "since": since, "until": until,
            "time_basis": {"accepted_usage": "owner decision UTC date; includes all runs of those cards",
                           "observed_usage": "request observation UTC date",
                           "unresolved_usage": "request observation UTC date, cards without an owner decision"},
            "rows": [group.public(name) for name, group in sorted(groups.items())],
            "cards_over_budget": len(exceeded), "review_reasons": review_stats(db, since, until)}


def as_csv(result):
    output = StringIO(newline="")
    columns = ("group", "currency", "accepted_cards", "accepted_cost", "observed_cost",
               "unresolved_cost", "cost_per_accepted_card", "observed_requests", "not_reported",
               *(prefix + "_" + field for prefix in ("accepted", "observed", "unresolved") for field in TOKEN_FIELDS),
               *("per_accepted_card_" + field for field in TOKEN_FIELDS))
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(columns)
    for row in result["rows"]:
        accepted, observed, unresolved = (row[label] for label in ("accepted_usage", "observed_usage", "unresolved_usage"))
        per_card = row["per_accepted_card"] or {}
        averages = per_card.get("amounts", {})
        average_tokens = per_card.get("tokens", {})
        currencies = sorted(set(accepted["amounts"]) | set(observed["amounts"]) | set(unresolved["amounts"])) or [""]
        name = row["group"]
        if name.startswith(("=", "+", "-", "@", "\t", "\r")):
            name = "'" + name
        for currency in currencies:
            writer.writerow((name, currency, row["accepted_cards"], accepted["amounts"].get(currency),
                             observed["amounts"].get(currency), unresolved["amounts"].get(currency),
                             averages.get(currency), observed["requests"], observed["not_reported"],
                             *(item["tokens"][field] for item in (accepted, observed, unresolved) for field in TOKEN_FIELDS),
                             *(average_tokens.get(field) for field in TOKEN_FIELDS)))
    return output.getvalue()
