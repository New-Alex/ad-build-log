"""SQLite schema and upgrade path for card databases."""

import sqlite3

import json

import usage_ledger
import collaboration
import panel_feed
import history_chain
import orchestrators


SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, goal TEXT NOT NULL, repo TEXT NOT NULL,
    base TEXT NOT NULL, config TEXT NOT NULL, check_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS criteria (
    task TEXT REFERENCES tasks(id), id TEXT, label TEXT NOT NULL, test TEXT, pr TEXT,
    must_fail_on_base INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (task, id)
);
CREATE TABLE IF NOT EXISTS proposals (
    number INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id),
    title TEXT NOT NULL, source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id), started TEXT NOT NULL,
    finished TEXT, status TEXT NOT NULL, reason TEXT, before TEXT NOT NULL,
    after TEXT, argv TEXT NOT NULL, cwd TEXT NOT NULL, exit_code INTEGER,
    stdout TEXT, stderr TEXT
);
CREATE TABLE IF NOT EXISTS evidence (
    attempt INTEGER REFERENCES attempts(id), criterion TEXT, fingerprint TEXT NOT NULL,
    passed INTEGER NOT NULL, details TEXT NOT NULL,
    PRIMARY KEY (attempt, criterion)
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id), who TEXT NOT NULL,
    basis TEXT NOT NULL, at TEXT NOT NULL, fingerprint TEXT NOT NULL,
    attempt INTEGER REFERENCES attempts(id)
);
CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id), at TEXT NOT NULL,
    fingerprint TEXT NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS protections (
    task TEXT REFERENCES tasks(id), pattern TEXT, PRIMARY KEY (task, pattern)
);
CREATE TABLE IF NOT EXISTS manual_reviews (
    decision INTEGER REFERENCES decisions(id), criterion TEXT, PRIMARY KEY (decision, criterion)
);
CREATE TABLE IF NOT EXISTS tree_reviews (
    attempt INTEGER PRIMARY KEY REFERENCES attempts(id), who TEXT NOT NULL,
    basis TEXT NOT NULL, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempt_owners (
    attempt INTEGER PRIMARY KEY REFERENCES attempts(id), pid INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS manifests (
    fingerprint TEXT PRIMARY KEY, head TEXT NOT NULL, check_json TEXT NOT NULL, files TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS base_checks (
    cache_key TEXT PRIMARY KEY, attempt INTEGER NOT NULL REFERENCES attempts(id),
    outcome TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS test_comparisons (
    attempt INTEGER PRIMARY KEY REFERENCES attempts(id), details TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id), executor TEXT NOT NULL,
    started TEXT NOT NULL, finished TEXT, status TEXT NOT NULL, reason TEXT,
    argv TEXT NOT NULL, cwd TEXT NOT NULL, exe TEXT NOT NULL, version TEXT,
    thread_id TEXT, exit_code INTEGER, usage TEXT, final_message TEXT,
    stdout TEXT, stderr TEXT, prompt TEXT NOT NULL, stop_requested TEXT,
    check_attempt INTEGER, owner_pid INTEGER, reviewed_by TEXT, review_basis TEXT
);
CREATE TABLE IF NOT EXISTS run_turns (
    run INTEGER PRIMARY KEY REFERENCES runs(id), data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS log_followers (
    run INTEGER PRIMARY KEY REFERENCES runs(id), path TEXT NOT NULL, owner TEXT, pid INTEGER,
    state TEXT, head BLOB NOT NULL DEFAULT X'', tail BLOB NOT NULL DEFAULT X'',
    pending BLOB NOT NULL DEFAULT X'', overflow INTEGER NOT NULL DEFAULT 0,
    identity TEXT, last_growth REAL NOT NULL, last_event TEXT
);
CREATE INDEX IF NOT EXISTS log_followers_path ON log_followers(path);
CREATE TABLE IF NOT EXISTS run_session_usage (
    run INTEGER PRIMARY KEY REFERENCES runs(id), path TEXT, data TEXT NOT NULL, checkpoint TEXT
);
CREATE INDEX IF NOT EXISTS run_session_usage_path ON run_session_usage(path);
CREATE TABLE IF NOT EXISTS run_events (
    run INTEGER REFERENCES runs(id), seq INTEGER, at TEXT NOT NULL,
    type TEXT NOT NULL, text TEXT NOT NULL, PRIMARY KEY (run, seq)
);
"""

LEGACY = """
CREATE TABLE IF NOT EXISTS openrouter_requests (
    generation TEXT PRIMARY KEY, run INTEGER NOT NULL REFERENCES runs(id)
);
CREATE INDEX IF NOT EXISTS openrouter_requests_run ON openrouter_requests(run);
CREATE TABLE IF NOT EXISTS openrouter_receipts (
    generation TEXT PRIMARY KEY REFERENCES openrouter_requests(generation),
    model TEXT NOT NULL, usd TEXT NOT NULL, tokens TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS provider_request_owners (
    request TEXT PRIMARY KEY, run INTEGER NOT NULL REFERENCES runs(id)
);
CREATE INDEX IF NOT EXISTS provider_request_owners_run ON provider_request_owners(run);

CREATE TABLE IF NOT EXISTS review_reason_history (
    id INTEGER PRIMARY KEY CHECK (id=1), recorded_from TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_reason_checks (
    attempt INTEGER PRIMARY KEY REFERENCES attempts(id)
);
CREATE TABLE IF NOT EXISTS review_reasons (
    attempt INTEGER REFERENCES review_reason_checks(attempt), criterion TEXT,
    category TEXT NOT NULL, detail TEXT,
    PRIMARY KEY (attempt, criterion, category)
);
CREATE TABLE IF NOT EXISTS decision_review_reasons (
    decision INTEGER REFERENCES decisions(id), criterion TEXT, category TEXT,
    PRIMARY KEY (decision, criterion, category)
);
"""


def initialize(db, timestamp):
    db.execute("PRAGMA journal_mode=WAL")
    migrations = (initial, unified_usage, per_turn_history, card_risk, card_budget, card_guidance, collaboration.migrate, panel_feed.migrate, history_chain.migrate, orchestrators.migrate, investigations)
    while True:
        with db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == len(migrations):
                return
            if not 0 <= version < len(migrations):
                raise ValueError(f"Database schema {version} is newer than this application")
            migrations[version](db, timestamp)
            db.execute(f"PRAGMA user_version={version + 1}")


def investigations(db, timestamp):
    db.execute("""CREATE TABLE observations (
        id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id), kind TEXT NOT NULL,
        fingerprint TEXT NOT NULL, digest TEXT NOT NULL, body TEXT NOT NULL,
        created TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(task,kind,fingerprint,digest)
    )""")


def initial(db, timestamp):
    # Both pre-versioned databases and new databases use this idempotent migration.
    for statement in (SCHEMA + LEGACY).split(";"):
        if statement.strip():
            db.execute(statement)
    db.execute("INSERT OR IGNORE INTO review_reason_history VALUES (1,?)", (timestamp,))
    add_columns(db, "criteria", (("pr", "TEXT"), ("must_fail_on_base", "INTEGER NOT NULL DEFAULT 1")))
    add_columns(db, "runs", (("log_sha256", "TEXT"), ("log_size", "INTEGER"), ("log_protocol", "TEXT")))


def add_columns(db, table, definitions):
    columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
    for name, kind in definitions:
        if name not in columns:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")

USAGE_SCHEMA = """
CREATE TABLE usage_requests (
    run INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    provider TEXT NOT NULL, scope TEXT NOT NULL, request_id TEXT NOT NULL, model TEXT,
    input INTEGER, cached_input INTEGER, cache_write INTEGER, output INTEGER, reasoning INTEGER,
    charge_amount TEXT, charge_currency TEXT, funding TEXT, source TEXT NOT NULL, observed_at TEXT,
    receipt INTEGER NOT NULL DEFAULT 0, receipt_tokens TEXT, provider_label TEXT,
    UNIQUE(provider, scope, request_id)
);
CREATE INDEX usage_requests_run ON usage_requests(run, provider);
CREATE INDEX usage_requests_observed ON usage_requests(observed_at, run);
CREATE INDEX usage_requests_priced ON usage_requests(run)
    WHERE provider!='@run' AND (charge_amount IS NOT NULL OR funding='included');
CREATE TABLE usage_parser_items (
    run INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    parser TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
    PRIMARY KEY (run, parser, key)
);
"""

def unified_usage(db, timestamp):
    for statement in USAGE_SCHEMA.split(";"):
        if statement.strip():
            db.execute(statement)
    owners = db.execute("SELECT generation,run FROM openrouter_requests ORDER BY generation")
    for generation, run in owners:
        bill = db.execute("SELECT * FROM openrouter_receipts WHERE generation=?", (generation,)).fetchone()
        payload = (dict(model=bill["model"], usage=json.loads(bill["tokens"]),
                        charge=("USD", bill["usd"]), receipt=True) if bill else {})
        usage_ledger.request(db, run, "OpenRouter", "", generation,
                             source="openrouter-receipt" if bill else "agent-log", **payload)
    for row in db.execute("SELECT request,run FROM provider_request_owners"):
        provider, scope, ident = usage_ledger.decode_legacy_identity(row["request"])
        db.execute("""INSERT INTO usage_requests(run,provider,scope,request_id,source,observed_at)
            VALUES (?,?,?,?,'legacy-request',(SELECT COALESCE(finished,started) FROM runs WHERE id=?))
            ON CONFLICT(provider,scope,request_id) DO NOTHING""",
            (row["run"], provider, scope, ident, row["run"]))
    for table in ("openrouter_receipts", "openrouter_requests", "provider_request_owners"):
        db.execute(f"DROP TABLE {table}")
    create_run_totals(db)


def create_run_totals(db):
    columns = ",".join(usage_ledger.FIELDS.values())
    expressions = ",".join(f"json_extract(NEW.usage,'$.{field}')" for field in usage_ledger.FIELDS)
    record = f"""INSERT INTO usage_requests
        (run,provider,scope,request_id,{columns},source,observed_at)
        SELECT NEW.id,'@run','',CAST(NEW.id AS TEXT),{expressions},'run-total',
               COALESCE(NEW.finished,NEW.started)
        WHERE NEW.usage IS NOT NULL AND json_valid(NEW.usage) AND json_type(NEW.usage)='object'
        ON CONFLICT(provider,scope,request_id) DO UPDATE SET
        {','.join(f'{column}=excluded.{column}' for column in usage_ledger.FIELDS.values())},
        observed_at=excluded.observed_at;"""
    db.execute(f"CREATE TRIGGER usage_run_insert AFTER INSERT ON runs BEGIN {record} END")
    db.execute(f"""CREATE TRIGGER usage_run_update AFTER UPDATE OF usage,finished ON runs BEGIN
        DELETE FROM usage_requests WHERE run=NEW.id AND provider='@run' AND NEW.usage IS NULL;
        {record}
        END""")
    db.execute("UPDATE runs SET usage=usage WHERE usage IS NOT NULL")



def per_turn_history(db, timestamp):
    db.execute("""CREATE TABLE usage_turns (
        run INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        stream TEXT NOT NULL, seq INTEGER NOT NULL, data TEXT NOT NULL,
        PRIMARY KEY(run,stream,seq)
    )""")
    db.execute("""INSERT INTO usage_turns
        SELECT t.run,'main',j.key,j.value FROM run_turns t,json_each(t.data) j""")
    db.execute("DROP TABLE run_turns")
    db.execute("""CREATE VIEW run_turns AS
        SELECT run,json_group_array(json(data) ORDER BY seq) AS data
        FROM usage_turns WHERE stream='main' GROUP BY run
    """)


def card_risk(db, timestamp):
    db.execute("""CREATE TABLE task_risk (
        task TEXT PRIMARY KEY REFERENCES tasks(id), policy TEXT NOT NULL, criteria TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE decision_risk (
        decision INTEGER PRIMARY KEY REFERENCES decisions(id), policy TEXT NOT NULL
    )""")


def card_budget(db, timestamp):
    db.execute("""CREATE TABLE task_budgets (
        task TEXT PRIMARY KEY REFERENCES tasks(id), settings TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE budget_events (
        task TEXT NOT NULL REFERENCES tasks(id), state TEXT NOT NULL, at TEXT NOT NULL,
        run INTEGER NOT NULL REFERENCES runs(id), data TEXT NOT NULL,
        PRIMARY KEY(task,state)
    )""")


def card_guidance(db, timestamp):
    add_columns(db, "criteria", (("pending_test", "INTEGER NOT NULL DEFAULT 0"),))
    db.execute("""CREATE TABLE task_proof (
        task TEXT PRIMARY KEY REFERENCES tasks(id), settings TEXT NOT NULL
    )""")
