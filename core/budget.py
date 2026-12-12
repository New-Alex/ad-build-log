"""Card limits and their first recorded crossings."""

from decimal import Decimal, InvalidOperation
import json
from pathlib import Path

from check_evidence import now
from usage import estimate, read_prices
from usage_ledger import counts, run_detail


def decimal(value, field):
    if type(value) not in (str, int, float, Decimal):
        raise ValueError(f"budget.{field}: expected a number")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"budget.{field}: expected a number") from None
    if not number.is_finite() or number <= 0 or not -100 <= number.adjusted() <= 100:
        raise ValueError(f"budget.{field}: expected a positive finite number")
    return number


def parse(raw):
    if not isinstance(raw, dict) or set(raw) - {"usd", "tokens", "warn_at"}:
        raise ValueError("budget: expected usd, tokens or warn_at")
    result = {}
    for key in ("usd", "warn_at"):
        if key in raw:
            result[key] = str(decimal(raw[key], key))
    if "tokens" in raw:
        if type(raw["tokens"]) is not int or not 0 < raw["tokens"] <= 2**63 - 1:
            raise ValueError("budget.tokens: expected a positive integer")
        result["tokens"] = raw["tokens"]
    if "warn_at" in result and not Decimal("0.1") <= Decimal(result["warn_at"]) <= 1:
        raise ValueError("budget.warn_at: use a fraction from 0.1 to 1")
    return result


def config_budget(task):
    return parse(json.loads(Path(task["config"]).read_text(encoding="utf-8-sig"),
                            parse_float=Decimal).get("budget", {}))


def create(db, task, brief):
    config_budget(task)
    if "budget" in brief:
        settings = parse(brief["budget"])
        db.execute("INSERT INTO task_budgets VALUES (?,?)", (task["id"], json.dumps(settings)))


def for_task(db, task):
    config = config_budget(task)
    row = db.execute("SELECT settings FROM task_budgets WHERE task=?", (task["id"],)).fetchone()
    if row:
        config.update(json.loads(row[0]))
    return config if "usd" in config or "tokens" in config else None


def run_totals(db, task):
    return db.execute("""
        SELECT r.id,r.executor,u.input,u.cached_input,u.cache_write,u.output,u.reasoning,s.data AS live
        FROM runs r LEFT JOIN usage_requests u ON u.run=r.id AND u.provider='@run'
        LEFT JOIN run_session_usage s ON s.run=r.id
        WHERE r.task=? AND r.status NOT IN ('running','duplicate') ORDER BY r.id
    """, (task,))


def priced_requests(db, run):
    return db.execute("""SELECT input,cached_input,cache_write,output,reasoning,charge_amount,charge_currency,funding
                         FROM usage_requests WHERE run=? AND provider!='@run'
                         AND (charge_amount IS NOT NULL OR funding='included')""", (run,))


def spending(db, task, cost):
    total_tokens, unknown_usd, observed = 0, 0, False
    totals, prices = {}, {}
    for run in run_totals(db, task["id"]):
        tokens = counts(run)
        token_total = tokens.get("input_tokens", 0) + tokens.get("output_tokens", 0)
        total_tokens += token_total
        if not cost:
            continue
        covered = {}
        paid_token_basis = True
        for row in priced_requests(db, run["id"]):
            paid_token_basis &= {"input_tokens", "output_tokens"} <= counts(row).keys()
            for field, value in counts(row).items():
                covered[field] = covered.get(field, 0) + value
            if row["charge_amount"] is not None:
                currency = row["charge_currency"]
                totals[currency] = totals.get(currency, Decimal(0)) + Decimal(row["charge_amount"])
            elif row["funding"] == "included":
                observed = True
        live = json.loads(run["live"]) if run["live"] else {}
        if live.get("amounts") and not db.execute("""SELECT 1 FROM usage_requests WHERE run=?
                    AND provider!='@run' AND source NOT IN ('legacy-request','agent-log','openrouter-receipt')
                    LIMIT 1""", (run["id"],)).fetchone():
            for currency, amount in live["amounts"].items():
                totals[currency] = totals.get(currency, Decimal(0)) + Decimal(amount)
            if live.get("requests") and live["covered"] == live["requests"]:
                continue
            paid_token_basis = False
        remainder = {field: max(0, count - covered.get(field, 0)) for field, count in tokens.items()}
        if not any(remainder.values()) and covered:
            continue
        executor = run["executor"]
        if executor not in prices:
            prices[executor] = read_prices(task["config"], executor)[0]
        if not paid_token_basis:
            # A receipt can omit token counts. Estimate only separately identified unbilled usage.
            unbilled_tokens = 0
            for row in run_detail(db, run["id"]):
                if row["charge_amount"] is not None or row["funding"] == "included":
                    continue
                unbilled = counts(row)
                price = estimate(unbilled, prices[executor])
                if price is not None:
                    totals["USD"] = totals.get("USD", Decimal(0)) + price
                    unbilled_tokens += unbilled["input_tokens"] + unbilled["output_tokens"]
            unknown_usd += max(0, remainder.get("input_tokens", 0) + remainder.get("output_tokens", 0) - unbilled_tokens)
            continue
        price = estimate(remainder, prices[executor])
        if price is None:
            unknown_usd += remainder.get("input_tokens", 0) + remainder.get("output_tokens", 0)
        else:
            observed = True
            totals["USD"] = totals.get("USD", Decimal(0)) + price
    if observed and "USD" not in totals:
        totals["USD"] = Decimal(0)
    return total_tokens, totals, unknown_usd


def evaluate(db, task):
    try:
        limit = for_task(db, task)
    except FileNotFoundError:
        return None
    if limit is None:
        return None
    tokens, amounts, unknown = spending(db, task, "usd" in limit)
    comparisons = {}
    if "tokens" in limit:
        comparisons["tokens"] = (tokens, limit["tokens"])
    if "usd" in limit and "USD" in amounts:
        comparisons["usd"] = (amounts["USD"], Decimal(limit["usd"]))
    ratios = {name: Decimal(value) / Decimal(maximum) for name, (value, maximum) in comparisons.items()}
    maximum = max(ratios.values(), default=Decimal(0))
    state = "exceeded" if maximum > 1 else "warning" if maximum >= Decimal(limit.get("warn_at", "0.8")) else "ok"
    return {"state": state, "limit": limit, "tokens": tokens,
            "amounts": {currency: str(value) for currency, value in amounts.items()},
            "without_usd_price": unknown,
            "percent": {name: str(round(value * 100, 1)) for name, value in ratios.items()}}


def record(db, run):
    task = db.execute("SELECT t.* FROM tasks t JOIN runs r ON r.task=t.id WHERE r.id=?", (run,)).fetchone()
    status = evaluate(db, task)
    if status and status["state"] != "ok":
        db.execute("""INSERT INTO budget_events(task,state,at,run,data) VALUES (?,?,?,?,?)
                      ON CONFLICT(task,state) DO NOTHING""",
                   (task["id"], status["state"], now(), run, json.dumps(status)))


def events(db, task):
    return [{**dict(row), "data": json.loads(row["data"])} for row in db.execute(
        "SELECT state,at,run,data FROM budget_events WHERE task=? ORDER BY at,state", (task,))]


def summary(status, history):
    usd = status["amounts"].get("USD")
    currency_line = " · ".join(f"{currency} {value}" for currency, value in status["amounts"].items())
    text = ["", "## Card budget", "", f"- {status['state']} · {status['tokens']:,} input and output tokens"
            + (f" · {currency_line}" if currency_line else "")]
    if "usd" in status["limit"]:
        text.append(f"- USD limit {status['limit']['usd']}" + (" · usage not reported in USD" if usd is None else ""))
    if "tokens" in status["limit"]:
        text.append(f"- Token limit {status['limit']['tokens']:,}")
    for item in history:
        text.append(f"- {item['at']} · {item['state']} · log {item['run']}")
    return text
