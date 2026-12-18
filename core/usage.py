"""Token usage and cost of agent runs, per card and across the database.

Every run of a card counts, failed and stopped ones too: the price of an accepted
card is what all its attempts cost. Money appears only when the trusted config
gives prices per million tokens; the code has no prices of its own.
"""

import json
from decimal import Decimal, localcontext

import usage_ledger
from pathlib import Path

PRICE_KEYS = ("input", "cached_input", "output")


def read_prices(config_path, executor):
    """Prices of one executor from the config, or (None, reason)."""
    try:
        config = json.loads(Path(config_path).read_text(encoding="utf-8-sig"), parse_float=Decimal)
    except (OSError, ValueError) as error:
        return None, f"config not readable: {error}"
    if not isinstance(config, dict) or not isinstance(config.get("executors", {}), dict):
        return None, "invalid prices"
    entry = config.get("executors", {}).get(executor, {})
    if not isinstance(entry, dict):
        return None, "invalid prices"
    raw = entry.get("prices")
    if raw is None:
        return None, "no prices"
    if not isinstance(raw, dict) or any(key not in PRICE_KEYS for key in raw):
        return None, "invalid prices"
    prices = {}
    for key in PRICE_KEYS:
        value = raw.get(key, raw.get("input") if key == "cached_input" else None)
        if type(value) not in (int, Decimal) or not Decimal(value).is_finite() or value < 0 or Decimal(value) > Decimal("1.7976931348623157e308"):
            return None, "invalid prices"
        prices[key] = Decimal(value)
    return prices, None


def empty():
    return {"runs": 0, "runs_without_usage": 0, "input_tokens": 0, "cached_input_tokens": 0,
            "output_tokens": 0, "cost": Decimal(0), "priced": True, "notes": []}


def estimate(usage, prices):
    if prices is None or not {"input_tokens", "output_tokens"} <= usage.keys():
        return None
    entered = usage["input_tokens"]
    cached = min(usage.get("cached_input_tokens", 0), entered)
    return ((entered - cached) * prices["input"] + cached * prices["cached_input"]
            + usage["output_tokens"] * prices["output"]) / 1_000_000


def add_run(total, usage, prices, note=None):
    total["runs"] += 1
    if prices is None:
        # An executor without prices hides the money total even if this run reported no usage.
        total["priced"] = False
        if note and note not in total["notes"]:
            total["notes"].append(note)
    if not usage:
        total["runs_without_usage"] += 1
        return
    tokens_in = int(usage.get("input_tokens") or 0)
    cached = min(int(usage.get("cached_input_tokens") or 0), tokens_in)
    tokens_out = int(usage.get("output_tokens") or 0)
    total["input_tokens"] += tokens_in
    total["cached_input_tokens"] += cached
    total["output_tokens"] += tokens_out
    if prices is None:
        return
    total["cost"] += ((tokens_in - cached) * prices["input"] + cached * prices["cached_input"]
                      + tokens_out * prices["output"]) / 1_000_000


def merge(target, part):
    for key in ("runs", "runs_without_usage", "input_tokens", "cached_input_tokens", "output_tokens", "cost"):
        target[key] += part[key]
    target["priced"] = target["priced"] and part["priced"]
    target["notes"] += [note for note in part["notes"] if note not in target["notes"]]


def finish(total):
    """Round the cost and drop it when some runs had no prices."""
    result = dict(total)
    cost = total["cost"]
    known = total["priced"] and total["runs"] > total["runs_without_usage"] and cost.is_finite()
    with localcontext() as context:
        context.prec = max(28, cost.adjusted() + 9) if known else 28
        result["cost"] = float(round(cost, 6)) if known else None
    return result


def collect(db, task, by_executor):
    """Add the finished runs of one card to by_executor, unrounded."""
    prices_cache = {}
    for row in usage_ledger.summary_rows(db, task["id"]):
        name = row["executor"]
        if name not in prices_cache:
            prices_cache[name] = read_prices(task["config"], name)
        prices, reason = prices_cache[name]
        usage = usage_ledger.counts(row)
        add_run(by_executor.setdefault(name, empty()), usage, prices, f"{name}: {reason}" if reason else None)


def card_usage(db, task):
    """Usage of all runs of one card: total and per executor."""
    by_executor = {}
    collect(db, task, by_executor)
    total = empty()
    for part in by_executor.values():
        merge(total, part)
    return {"total": finish(total), "executors": {name: finish(part) for name, part in by_executor.items()}}


def run_cost(task, executor, usage):
    prices, reason = read_prices(Path(task["config"]), executor)
    total = empty()
    add_run(total, usage, prices, reason)
    return finish(total)["cost"]


def describe(usage):
    """One line for the card header and the handoff summary."""
    if usage["runs"] == 0:
        return "Agent usage: no runs"
    text = (f"Agent usage: {usage['runs']} run{'s' if usage['runs'] != 1 else ''} · input "
            f"{usage['input_tokens']:,} (cached {usage['cached_input_tokens']:,}) · output "
            f"{usage['output_tokens']:,}")
    if usage["cost"] is not None:
        text += f" · ${usage['cost']:.4f}"
    if usage["runs_without_usage"]:
        text += f" · {usage['runs_without_usage']} without usage data"
    return text


def _sum(db, cards):
    """Totals over cards, summed before rounding."""
    by_executor = {}
    for task in cards:
        part = {}
        collect(db, task, part)
        for name, value in part.items():
            merge(by_executor.setdefault(name, empty()), value)
    total = empty()
    for part in by_executor.values():
        merge(total, part)
    return finish(total)


def _per_card(total, count):
    if not count:
        return None
    per_card = {key: round(total[key] / count, 1) for key in ("input_tokens", "cached_input_tokens", "output_tokens")}
    per_card["cost"] = round(total["cost"] / count, 6) if total["cost"] is not None else None
    return per_card


def stats(db, accepted):
    """Totals across the database. `accepted` is the set of card ids with an owner decision.

    Two numbers per accepted card: what the accepted cards themselves cost (all their
    attempts included), and the same plus what cards that were never accepted added on top.
    """
    cards = [dict(row) for row in db.execute("SELECT * FROM tasks ORDER BY id")]
    kept = [task for task in cards if task["id"] in accepted]
    rest = [task for task in cards if task["id"] not in accepted]
    total, kept_usage, rest_usage = _sum(db, cards), _sum(db, kept), _sum(db, rest)
    share = None
    if total["input_tokens"] + total["output_tokens"]:
        share = round(100 * (rest_usage["input_tokens"] + rest_usage["output_tokens"])
                      / (total["input_tokens"] + total["output_tokens"]), 1)
    return {"cards": len(cards), "accepted": len(kept), "usage": total,
            "accepted_cards_usage": kept_usage, "not_accepted_usage": rest_usage,
            "per_accepted_card": _per_card(kept_usage, len(kept)),
            "per_accepted_card_with_not_accepted": _per_card(total, len(kept)),
            "not_accepted_share_percent": share,
            "formula": ("per accepted card = usage of all runs of accepted cards / accepted cards; "
                        "with not accepted = usage of all runs of all cards / accepted cards; "
                        "not accepted = open cards and cards that were dropped")}
