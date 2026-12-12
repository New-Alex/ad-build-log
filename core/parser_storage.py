"""Persist request bookkeeping and turns independently of the follower checkpoint."""

import json


MISSING = object()


class ParserItems:
    def __init__(self, db, run, parser, data=None):
        self.db, self.run, self.parser = db, run, parser
        self.pending = dict(data or {})

    def get(self, key, default=None):
        if key in self.pending:
            return self.pending[key]
        row = self.db.execute("SELECT value FROM usage_parser_items WHERE run=? AND parser=? AND key=?",
                              (self.run, self.parser, key)).fetchone()
        return json.loads(row[0]) if row else default

    def __contains__(self, key):
        return self.get(key, MISSING) is not MISSING

    def __getitem__(self, key):
        value = self.get(key, MISSING)
        if value is MISSING:
            raise KeyError(key)
        return value

    def __setitem__(self, key, value):
        self.pending[key] = value

    def setdefault(self, key, value):
        found = self.get(key, MISSING)
        if found is MISSING:
            self[key] = value
            return value
        return found

    def flush(self):
        self.db.executemany("""INSERT INTO usage_parser_items VALUES (?,?,?,?)
            ON CONFLICT(run,parser,key) DO UPDATE SET value=excluded.value""",
            ((self.run, self.parser, key, json.dumps(value, ensure_ascii=False))
             for key, value in self.pending.items()))
        self.pending.clear()


class Turns:
    def __init__(self, db, run, stream, initial=None):
        self.db, self.run, self.stream = db, run, stream
        self.pending = {}
        self.length = db.execute("SELECT COALESCE(MAX(seq)+1,0) FROM usage_turns WHERE run=? AND stream=?",
                                 (run, stream)).fetchone()[0]
        if initial is not None:
            for index, value in enumerate(initial):
                self[index] = value
            self.length = max(self.length, len(initial))

    def __len__(self):
        return self.length

    def __getitem__(self, index):
        if index < 0:
            index += self.length
        if index in self.pending:
            return self.pending[index]
        row = self.db.execute("SELECT data FROM usage_turns WHERE run=? AND stream=? AND seq=?",
                              (self.run, self.stream, index)).fetchone()
        if row is None:
            raise IndexError(index)
        return json.loads(row[0])

    def __setitem__(self, index, value):
        if index < 0:
            index += self.length
        self.pending[index] = value

    def append(self, value):
        self[self.length] = value
        self.length += 1

    def flush(self):
        self.db.executemany("""INSERT INTO usage_turns VALUES (?,?,?,?)
            ON CONFLICT(run,stream,seq) DO UPDATE SET data=excluded.data""",
            ((self.run, self.stream, index, json.dumps(value, ensure_ascii=False))
             for index, value in self.pending.items()))
        self.pending.clear()


def replace_turns(db, run, turns):
    db.execute("DELETE FROM usage_turns WHERE run=? AND stream='main'", (run,))
    Turns(db, run, "main", turns).flush()


def session_data(db, run, stream, data):
    if data is None:
        return
    for name in ("message_turns", "seen_turns"):
        prior = data.get(name)
        if not isinstance(prior, ParserItems):
            data[name] = ParserItems(db, run, stream + ":" + name, prior)
    if not isinstance(data.get("turns"), Turns):
        data["turns"] = Turns(db, run, stream, data.get("turns"))


def small_session(data):
    return {key: value for key, value in data.items() if key not in ("message_turns", "seen_turns", "turns")}


def flush_session(data):
    for name in ("message_turns", "seen_turns", "turns"):
        data[name].flush()
