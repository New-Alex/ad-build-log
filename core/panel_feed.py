"""Small persistent change feed shared by the panel, CLI and MCP process."""


def migrate(db, timestamp):
    db.execute("""CREATE TABLE panel_events (
        seq INTEGER PRIMARY KEY, task TEXT NOT NULL, section TEXT NOT NULL,
        item INTEGER NOT NULL, at REAL NOT NULL)""")
    db.execute("CREATE INDEX panel_events_task ON panel_events(task,seq)")
    events = (
        ("attempt_start", "INSERT", "attempts", "NEW.task", "check", "NEW.id"),
        ("attempt_update", "UPDATE OF finished,status", "attempts", "NEW.task", "check", "NEW.id"),
        ("run_attach", "INSERT", "runs", "NEW.task", "run", "NEW.id"),
        ("run_update", "UPDATE OF status,final_message,usage", "runs", "NEW.task", "run", "NEW.id"),
        ("run_log_item", "INSERT", "run_events", "(SELECT task FROM runs WHERE id=NEW.run)", "run", "NEW.run"),
        ("run_usage", "INSERT", "usage_requests", "(SELECT task FROM runs WHERE id=NEW.run)", "run", "NEW.run"),
        ("run_usage_update", "UPDATE", "usage_requests", "(SELECT task FROM runs WHERE id=NEW.run)", "run", "NEW.run"),
        ("session_insert", "INSERT", "run_session_usage", "(SELECT task FROM runs WHERE id=NEW.run)", "run", "NEW.run"),
        ("session_update", "UPDATE OF data", "run_session_usage", "(SELECT task FROM runs WHERE id=NEW.run)", "run", "NEW.run"),
        ("review_roles", "INSERT", "review_run_roles", "(SELECT task FROM runs WHERE id=NEW.run)", "run", "NEW.run"),
        ("review_event", "INSERT", "review_messages", "NEW.task", "review", "NEW.id"),
        ("decision_event", "INSERT", "decisions", "NEW.task", "check", "COALESCE(NEW.attempt,0)"),
        ("variant_saved", "INSERT", "review_variants", "NEW.task", "variant", "NEW.id"),
        ("variant_updated", "UPDATE", "review_variants", "NEW.task", "variant", "NEW.id"),
    )
    for name, operation, table, task, section, item in events:
        db.execute(f"""CREATE TRIGGER panel_{name} AFTER {operation} ON {table}
            BEGIN INSERT INTO panel_events(task,section,item,at)
            SELECT {task}, '{section}', {item}, unixepoch('subsec') WHERE {task} IS NOT NULL; END""")


def cursor(db, task):
    return db.execute("SELECT COALESCE(MAX(seq),0) FROM panel_events WHERE task=?", (task,)).fetchone()[0]


def since(db, task, sequence):
    return [dict(row) for row in db.execute("""SELECT seq,section,item,at FROM panel_events
             WHERE task=? AND seq>? ORDER BY seq LIMIT 250""", (task, sequence))]
