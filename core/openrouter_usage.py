
"""Attach OpenRouter request usage from files selected by the owner."""

from decimal import Decimal
import json
from pathlib import Path

from session_usage import add, label
import usage_ledger as ledger
import budget
from usage_ledger import GENERATION


MAX_RECEIPTS = 1_000_000

TOKEN_FIELDS = {
    "native_tokens_prompt": "input_tokens", "native_tokens_cached": "cached_input_tokens",
    "native_tokens_completion": "output_tokens", "native_tokens_reasoning": "reasoning_output_tokens",
}


def register(db, run, generations):
    overlaps = False
    for generation in generations:
        owner, _ = ledger.request(db, run, "OpenRouter", "", generation, source="agent-log")
        overlaps |= owner != run
    return overlaps


def reconcile(db, run, generations):
    previous = db.execute("""SELECT request_id,receipt FROM usage_requests
        WHERE run=? AND provider='openrouter' AND source IN ('agent-log','openrouter-receipt')""", (run,))
    obsolete = [(ident, receipt) for ident, receipt in previous if ident not in generations]
    if any(receipt for _, receipt in obsolete):
        raise ValueError("Changing the log format would detach an imported OpenRouter receipt")
    db.executemany("DELETE FROM usage_requests WHERE provider='openrouter' AND scope='' AND request_id=?",
                   ((ident,) for ident, _ in obsolete))


def read(path):
    with Path(path).open("rb") as stream:
        content = stream.read(MAX_RECEIPTS + 1)
    if len(content) > MAX_RECEIPTS:
        raise ValueError("The receipt file is larger than 1 MB")
    try:
        source = content.decode("utf-8-sig")
        try:
            rows = json.loads(source, parse_float=Decimal)
        except json.JSONDecodeError:
            rows = [json.loads(line, parse_float=Decimal) for line in source.splitlines() if line.strip()]
    except (UnicodeError, ValueError):
        raise ValueError("Expected OpenRouter generation JSON or JSONL") from None
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list) or not rows:
        raise ValueError("No OpenRouter receipts in the file")
    result = {}
    for row in rows:
        data = row.get("data", row) if isinstance(row, dict) else None
        if not isinstance(data, dict):
            raise ValueError("Expected an OpenRouter generation record")
        generation, model, usd = data.get("id"), label(data.get("model")), data.get("total_cost")
        if (not isinstance(generation, str) or not GENERATION.fullmatch(generation) or model is None
                or type(usd) not in (int, Decimal) or not Decimal(usd).is_finite() or usd < 0):
            raise ValueError("Receipt needs a generation ID, a model and a non-negative total_cost")
        tokens = {}
        for source, target in TOKEN_FIELDS.items():
            if data.get(source) is not None:
                count = data[source]
                if type(count) is not int or count < 0:
                    raise ValueError("Receipt token counts must be non-negative integers")
                tokens[target] = count
        saved = (model, Decimal(usd), tokens)
        if generation in result and result[generation] != saved:
            raise ValueError("The file contains disagreeing receipts for the same generation")
        result[generation] = saved
    return result


def attach(db, task, path):
    receipts = read(path)
    inserted = 0
    changed_runs = set()
    with db:
        db.execute("BEGIN IMMEDIATE")
        for generation, (model, usd, tokens) in receipts.items():
            row = ledger.get(db, "OpenRouter", "", generation)
            owner = db.execute("SELECT task FROM runs WHERE id=?", (row["run"],)).fetchone() if row else None
            if owner is None or owner["task"] != task:
                raise ValueError("A receipt does not match a generation recorded for this card")
            if row["receipt"]:
                if (model, usd, tokens) != (row["model"], Decimal(row["charge_amount"]), json.loads(row["receipt_tokens"])):
                    raise ValueError("An existing receipt disagrees with this generation")
                continue
            ledger.request(db, row["run"], "OpenRouter", "", generation, model=model, usage=tokens,
                           charge=("USD", usd), source="openrouter-receipt", receipt=True)
            inserted += 1
            changed_runs.add(row["run"])
        for run in changed_runs:
            budget.record(db, run)
    return {"added": inserted, "repeated": len(receipts) - inserted}


def for_card(db, task):
    rows = db.execute("""SELECT r.id, u.*
        FROM runs r JOIN usage_requests u ON r.id=u.run
        WHERE r.task=? AND r.status!='duplicate' AND u.provider='openrouter' AND u.scope=''
        ORDER BY r.id,u.request_id
    """, (task,))
    ledger = {}
    for row in rows:
        account = ledger.setdefault(row["id"], {"requests": 0, "receipts": 0, "models": {}, "usage": {}, "known": {}})
        account["requests"] += 1
        if row["receipt"]:
            account["receipts"] += 1
            model = account["models"].setdefault(row["model"], {
                "usd": Decimal(0), "usage": {}, "known": {}, "receipts": 0,
            })
            model["usd"] += Decimal(row["charge_amount"])
            model["receipts"] += 1
            tokens = json.loads(row["receipt_tokens"])
            model["usage"] = add(model["usage"], tokens)
            model["known"] = add(model["known"], dict.fromkeys(tokens, 1))
            account["usage"] = add(account["usage"], tokens)
            account["known"] = add(account["known"], dict.fromkeys(tokens, 1))
    result = {}
    for run, recorded in ledger.items():
        model_list = [{"model": model, "provider": "OpenRouter", "usd": str(details["usd"]),
                       "usage": {key: value for key, value in details["usage"].items()
                                 if details["known"].get(key) == details["receipts"]}}
                      for model, details in recorded["models"].items()]
        total_usage = {key:value for key,value in recorded["usage"].items()
                       if recorded["known"].get(key) == recorded["requests"]}
        result[run] = {"requests": recorded["requests"], "receipts": recorded["receipts"], "models": model_list,
                       "usage": total_usage, "usd": str(sum((Decimal(model["usd"]) for model in model_list), Decimal(0))) if model_list else None}
    return result


def card_total(runs):
    total = None
    missing = 0
    pending = 0
    currencies = {}
    external = False
    for run in runs:
        if run["status"] == "duplicate":
            continue
        bill = run["reported_charge"]
        live = run.get("live") or {}
        if "amounts" in live:
            external = True
            for currency, amount in live["amounts"].items():
                currencies[currency] = currencies.get(currency, Decimal(0)) + Decimal(amount)
            imported = bill["receipts"] if bill else 0
            if not live["requests"] or live["covered"] + imported < live["requests"]:
                missing += 1
        elif bill is None or bill["receipts"] != bill["requests"]:
            missing += 1
        if bill and bill["usd"] is not None:
            total = (total or Decimal(0)) + Decimal(bill["usd"])
        if run["status"] == "following":
            pending += 1
    if total is not None or "USD" in currencies:
        total = (total or Decimal(0)) + currencies.get("USD", Decimal(0))
    result = {"usd": None if total is None else str(total), "runs_without_full_charge": missing,
              "following_runs": pending}
    if external:
        if total is not None:
            currencies["USD"] = total
        result["currencies"] = {currency: str(amount) for currency, amount in currencies.items()}
    return result
