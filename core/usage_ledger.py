"""Canonical request identity and exact recorded usage."""

from decimal import Decimal
import json
import re

GENERATION = re.compile(r"gen-[a-zA-Z0-9_-]{10,150}")
FIELDS = {
    "input_tokens": "input", "cached_input_tokens": "cached_input",
    "cache_write_input_tokens": "cache_write", "output_tokens": "output",
    "reasoning_output_tokens": "reasoning",
}
SUMMARY_PROVIDER = "@run"


def key(provider, scope, ident):
    provider = provider.casefold()
    return provider, "" if provider == "openrouter" and GENERATION.fullmatch(ident) else scope or "", ident


def counts(row):
    return {field: row[column] for field, column in FIELDS.items() if row[column] is not None}


def get(db, provider, scope, ident):
    return db.execute(
        "SELECT * FROM usage_requests WHERE provider=? AND scope=? AND request_id=?",
        key(provider, scope, ident),
    ).fetchone()


def request(db, run, provider, scope, ident, *, model=None, usage=None, charge=None,
            funding=None, source, observed_at=None, receipt=False, revise=False):
    """Claim the request or enrich its existing row. Return its owner and whether it changed."""
    identity = key(provider, scope, ident)
    old = get(db, *identity)
    usage = usage or {}
    receipt_tokens = json.dumps(usage, sort_keys=True) if receipt else None
    if old:
        previous = counts(old)
        old_charge = (old["charge_currency"], Decimal(old["charge_amount"])) if old["charge_amount"] is not None else None
        new_charge = (charge[0], Decimal(charge[1])) if charge else None
        if (old["model"] and model and old["model"] != model
                or old_charge and new_charge and old_charge != new_charge
                or old["funding"] and funding and old["funding"] != funding
                or not (revise and old["run"] == run) and any(
                    field in previous and previous[field] != value for field, value in usage.items())):
            raise ValueError("A repeated request disagrees with its recorded usage")
        if old["run"] != run:
            return old["run"], False
        model = model or old["model"]
        usage = {**previous, **usage}
        charge = charge or old_charge
        funding = funding or old["funding"]
        if old["source"] not in {"legacy-request", "agent-log"} and (charge is None or old_charge):
            source = old["source"]
        receipt = receipt or old["receipt"]
        receipt_tokens = old["receipt_tokens"] or receipt_tokens
        observed_at = old["observed_at"]
    if observed_at is None:
        observed_at = db.execute("SELECT COALESCE(finished,started) FROM runs WHERE id=?", (run,)).fetchone()[0]
    values = (model, *(usage.get(field) for field in FIELDS),
              str(Decimal(charge[1])) if charge else None, charge[0] if charge else None,
              funding, source, observed_at, int(receipt), receipt_tokens, provider)
    if old and tuple(old[column] for column in (
            "model", *FIELDS.values(), "charge_amount", "charge_currency", "funding",
            "source", "observed_at", "receipt", "receipt_tokens", "provider_label"))[:-1] == values[:-1]:
        return run, False
    db.execute("""
        INSERT INTO usage_requests (
            run,provider,scope,request_id,model,input,cached_input,cache_write,output,reasoning,
            charge_amount,charge_currency,funding,source,observed_at,receipt,receipt_tokens,provider_label
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(provider, scope, request_id) DO UPDATE SET
            model=excluded.model,input=excluded.input,cached_input=excluded.cached_input,
            cache_write=excluded.cache_write,output=excluded.output,reasoning=excluded.reasoning,
            charge_amount=excluded.charge_amount,charge_currency=excluded.charge_currency,
            funding=excluded.funding,source=excluded.source,receipt=excluded.receipt,
            receipt_tokens=excluded.receipt_tokens,
            provider_label=COALESCE(usage_requests.provider_label,excluded.provider_label)
        """, (run, *identity, *values))
    return run, True


def summary_rows(db, task):
    """Compatibility totals; one canonical reported total per run."""
    return db.execute("""
        SELECT r.executor, u.input,u.cached_input,u.cache_write,u.output,u.reasoning
        FROM runs r LEFT JOIN usage_requests u ON u.run=r.id AND u.provider='@run'
        WHERE r.task=? AND r.status NOT IN ('running','duplicate') ORDER BY r.id
    """, (task,))


def decode_legacy_identity(raw):
    provider, scope, ident = json.loads(raw)
    return key(provider, scope, ident)

def run_detail(db, run):
    rows = list(db.execute("""SELECT * FROM usage_requests WHERE run=? AND provider!='@run'
                              AND source!='legacy-request' ORDER BY rowid""", (run,)))
    local = any(row["source"] in {"claude-session", "codex-session"} for row in rows)
    return [row for row in rows if not local or row["source"] not in {"claude", "codex"}]
