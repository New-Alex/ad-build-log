"""Small local example with a partial fix and a second customer's check."""
from contextlib import closing
import json
from pathlib import Path

from make_example import git


PROGRAM = '''class Calendar:
    def __init__(self):
        self.slots = {}
        self.cancelled = set()

    def book(self, customer, slot):
        if slot in self.slots:
            return None
        ticket = (customer, slot)
        self.slots[slot] = ticket
        return ticket

    def cancel(self, ticket):
        pass
'''

FIRST = '''import unittest
from calendar_app import Calendar


class Bookings(unittest.TestCase):
    def test_cancel(self):
        calendar = Calendar()
        ticket = calendar.book("A", "X")
        calendar.cancel(ticket)
        self.assertIn(ticket, calendar.cancelled)
'''

SECOND = '''
    def test_rebook(self):
        calendar = Calendar()
        ticket = calendar.book("A", "X")
        calendar.book("C", "Y")
        self.assertIsNone(calendar.book("B", "X"))
        calendar.cancel(ticket)
        self.assertEqual(calendar.book("B", "X"), ("B", "X"))
        calendar.cancel(ticket)
        self.assertEqual(calendar.slots["X"], ("B", "X"))
        self.assertIsNone(calendar.book("B", "Y"))
'''


def demo(target):
    from acceptance import Acceptance
    repo = Path(target).resolve()
    db = repo.with_name(repo.name + ".cards.sqlite")
    config = repo.with_name(repo.name + ".checks.json")
    if any(p.exists() for p in (repo, db, config)):
        raise ValueError("Use a new folder for the sample")
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text("__pycache__/\n")
    (repo / ".gitattributes").write_text("* text=auto eol=lf\n")
    program = repo / "calendar_app.py"
    tests = repo / "test_calendar.py"
    tests.write_text(FIRST, newline="\n")
    partial = PROGRAM.replace("pass", "self.cancelled.add(ticket)")
    fixed = partial + """        if self.slots.get(ticket[1]) == ticket:
            del self.slots[ticket[1]]
"""
    for branch, code in (("main", PROGRAM), ("partial", partial), ("fixed", fixed)):
        if branch != "main":
            git(repo, "switch", "-qc", branch)
        program.write_text(code, newline="\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", branch)
    git(repo, "switch", "-q", "partial")
    with config.open("x", encoding="utf8") as out:
        json.dump({"checks": {"booking": {"version": "1", "cwd": ".", "timeout": 90,
                  "argv": ["{python}", "-B", "-m", "unittest", "-v"]}}}, out)
    with db.open("xb"):
        pass
    app = Acceptance(db)
    with closing(app.db):
        app.create({"repo": str(repo), "config": str(config), "base": "main", "check": "booking",
                    "id": "BOOK", "goal": "Cancel a booking and immediately release its slot",
                    "risk": {"default": "low", "low_paths": ["*.py"]},
                    "criteria": [{"id": "A", "label": "A sees the cancellation", "test": "test_cancel"},
                                 {"id": "B", "label": "B can book the same slot", "pending_test": True}]}, repo.parent)
    return repo


def add_example(app):
    task = app.task("BOOK")
    repo = Path(task["repo"])
    path = repo / "test_calendar.py"
    if path.is_symlink() or path.read_text(encoding="utf8") != FIRST:
        raise ValueError("Expected the original booking sample test")
    with app.db:
        app.db.execute("BEGIN IMMEDIATE")
        if app.tree_blocker(str(repo)):
            raise ValueError("Wait for the check to finish")
        if app.db.execute("""UPDATE criteria SET pending_test=0,test='test_rebook'
                WHERE task='BOOK' AND id='B' AND pending_test=1""").rowcount != 1:
            raise ValueError("The sample already has a second test")
        with path.open("a", encoding="utf8", newline="\n") as stream:
            stream.write(SECOND)
    return {"linked": "B", "next": "Check BOOK on partial, then switch to fixed and repeat."}


def walkthrough(repo):
    """Run only on the freshly generated tutorial. Leave acceptance to the reader."""
    from acceptance import Acceptance
    from investigation import action
    app = Acceptance(repo.with_name(repo.name + ".cards.sqlite"))
    with closing(app.db):
        for step, label, outcome in [(1, "Status only", "unchecked"),
                                     (2, "Slot still occupied", "failed"),
                                     (3, "Same test after release", "protected")]:
            if step == 2:
                add_example(app)
            if step == 3:
                git(repo, "switch", "-q", "fixed")
            app.run("BOOK")
            data = action(app, dict(action="snapshot", task="BOOK", label=label))
            if data["criteria"][-1]["state"] != outcome:
                raise ValueError(f"Unexpected example outcome at step {step}. See the BOOK card")
            print(f"{step}. {label} - {outcome}")
