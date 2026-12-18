"""Per-card audit trail. TEMP triggers run only on application writer connections."""

import hashlib
import json

NOTICE = "history before v0.6.0 was not chained"
ZERO = "0" * 64
TABLES = {
    "tasks": "id", "criteria": "task", "attempts": "task", "evidence": "attempt",
    "summaries": "task", "decisions": "task", "manual_reviews": "decision",
    "tree_reviews": "attempt", "test_comparisons": "attempt", "runs": "task",
    "run_events": "run", "budget_events": "task", "review_messages": "task",
    "review_run_roles": "run", "review_variants": "task", "decision_risk": "decision",
    "task_risk": "task", "task_budgets": "task", "task_proof": "task",
    "review_reasons": "attempt", "decision_review_reasons": "decision",
    "publications": "task", "proposals": "task", "protections": "task",
    "usage_requests": "run", "usage_turns": "run", "observations": "task",
}


def digest(*fields):
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, separators=(",", ":"),
                                     sort_keys=True).encode()).hexdigest()


def owner(table, prefix):
    key = TABLES[table]
    if key in ("task", "id"):
        return prefix + key
    return f"(SELECT task FROM {key}s WHERE id={prefix}{key})"


def columns(db, table):
    return [r[1] for r in db.execute(f"PRAGMA table_info({table})")]


def migrate(db, timestamp):
    db.execute("""CREATE TABLE publications(id INTEGER PRIMARY KEY, task TEXT, at TEXT,
                target TEXT, kind TEXT, remote INTEGER, result TEXT)""")
    db.execute("""CREATE TABLE history(seq INTEGER PRIMARY KEY, task TEXT, source TEXT,
        item INTEGER, at TEXT, action TEXT, payload TEXT, prev_hash TEXT, hash TEXT)""")
    db.execute("CREATE INDEX history_card ON history(task,seq)")
    db.execute("CREATE TABLE history_heads(task TEXT PRIMARY KEY, hash TEXT)")
    rows = []
    for table in TABLES:
        fields = columns(db, table)
        if table == "observations" and not fields:  # Added after the baseline migration
            continue
        for row in db.execute(f"SELECT t.rowid,{owner(table,'t.')},t.* FROM {table} t"):
            record = dict(zip(fields, tuple(row)[2:]))
            at = record.get("at") or record.get("started") or timestamp
            rows.append((at, row[1], table, row[0], digest(*tuple(row)[2:])))
    heads = {}
    sequence = 0

    def append(task, source, item, at, value):
        nonlocal sequence
        sequence += 1
        previous = heads.get(task, ZERO)
        event = (sequence, task, source, item, at, "baseline", value, previous)
        heads[task] = digest(*event)
        db.execute("INSERT INTO history VALUES(?,?,?,?,?,?,?,?,?)", (*event, heads[task]))

    for at, task, table, item, value in sorted(rows):
        if task not in heads:
            append(task, "migration", 0, timestamp, NOTICE)
        append(task, table, item, at, value)
    db.executemany("INSERT INTO history_heads VALUES(?,?)", heads.items())


def install(db):
    db.create_function("adbl_digest", -1, digest, deterministic=True)
    for table in TABLES:
        fields = columns(db, table)
        for action in ("INSERT", "UPDATE", "DELETE"):
            ref = "OLD." if action == "DELETE" else "NEW."
            task = owner(table, ref)
            data = ",".join(ref + key for key in fields)
            db.execute(f"""CREATE TEMP TRIGGER audit_{table}_{action} AFTER {action} ON main.{table}
                BEGIN
                  INSERT INTO history(seq,task,source,item,at,action,payload,prev_hash,hash)
                  SELECT *,adbl_digest(n,t,s,i,a,k,p,h) FROM (
                    SELECT (SELECT COALESCE(MAX(seq),0)+1 FROM history) n,{task} t,'{table}' s,{ref}rowid i,
                      strftime('%Y-%m-%dT%H:%M:%fZ','now') a,'{action}' k,
                      adbl_digest({data}) p,
                      COALESCE((SELECT hash FROM history_heads WHERE task={task}),'{ZERO}') h);
                  INSERT INTO history_heads SELECT task,hash FROM history WHERE seq=last_insert_rowid()
                  ON CONFLICT(task) DO UPDATE SET hash=excluded.hash;
                END""")


def verify(db, task=None):
    heads, latest, notes = {}, {}, []
    for row in db.execute("SELECT * FROM history WHERE ? IS NULL OR task=? ORDER BY seq", (task, task)):
        card, table, item, at, action, value, prev, stamp = tuple(row)[1:]
        location = f"{table} ID {item} at {at} (event {row[0]})"
        if prev != heads.get(card, ZERO) or digest(*tuple(row)[:-1]) != stamp:
            raise ValueError("History mismatch: " + location)
        heads[card] = stamp
        if table == "migration":
            notes.append(card + ": " + value)
        else:
            latest[table, item] = (row[0], location, None if action == "DELETE" else value)
    for table in TABLES:
        for row in db.execute(f"SELECT t.rowid,t.* FROM {table} t WHERE ? IS NULL OR {owner(table,'t.')}=?",
                              (task, task)):
            key = table, row[0]
            if key not in latest:
                raise ValueError(f"Unrecorded change: {table} ID {row[0]}")
            if latest[key][2] is None:
                raise ValueError("Unexpected restored row: " + latest[key][1])
            if latest[key][2] == digest(*tuple(row)[1:]):
                del latest[key]
    for _, location, expected in sorted(latest.values()):
        if expected is not None:
            raise ValueError("History mismatch: " + location)
    stored = dict(db.execute("SELECT * FROM history_heads WHERE ? IS NULL OR task=?", (task, task)))
    if heads != stored or (task and task not in heads):
        raise ValueError("History head missing or inconsistent")
    return {"verified": heads, "notes": notes}
