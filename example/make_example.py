"""Build the sample Git repository: `main` with the bug and `fix` with the fix."""

import json
from pathlib import Path
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
FILES = ("README.md", "progress.py", "tests/__init__.py", "tests/test_progress.py", "tests/progress_pytest_test.py")
IDENTITY = ("-c", "user.name=AD Build Log", "-c", "user.email=example@localhost")


def git(repo, *args):
    subprocess.run(["git", *IDENTITY, "-C", str(repo), *args], check=True, capture_output=True)


def build(target):
    target = Path(target)
    target.mkdir(parents=True, exist_ok=False)
    for name in FILES:
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(HERE / name, target / name)
    (target / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    (target / ".gitattributes").write_text("* text=auto eol=lf\n", encoding="utf-8")
    git(target, "init", "-q", "-b", "main")
    git(target, "add", "-A")
    git(target, "commit", "-q", "-m", "Sample project: progress label with the zero bug")
    git(target, "switch", "-q", "-c", "fix")
    source = (target / "progress.py").read_text(encoding="utf-8")
    (target / "progress.py").write_text(source.replace("if not fraction:", "if fraction is None:"),
                                        encoding="utf-8", newline="\n")
    git(target, "commit", "-q", "-am", "Fix C1: zero is 0%, not a missing value")
    git(target, "switch", "-q", "main")
    return target


def demo(target):
    from contextlib import closing
    from acceptance import Acceptance

    target = Path(target).resolve()
    database = target.with_name(target.name + ".cards.sqlite")
    config = target.with_name(target.name + ".checks.json")
    if target.exists() or database.exists() or config.exists():
        raise FileExistsError("The target repository, card database or checks file already exists")
    repo = build(target)
    with config.open("x", encoding="utf-8") as stream:
        json.dump({"checks": {"progress": {"version": "1", "cwd": ".", "timeout": 90,
                   "argv": ["{python}", "-B", "-m", "unittest", "-v"]}}}, stream, indent=2)
    with database.open("xb"):
        pass
    app = Acceptance(database)
    with closing(app.db):
        app.create({"id": "T-12", "goal": "Show 0% when no work has started", "base": "main",
                    "config": str(config), "repo": str(repo), "check": "progress",
                    "risk": {"high_paths": ["progress.py"], "low_paths": ["*.md"]},
                    "budget": {"tokens": 500000, "usd": "2.00"},
                    "proof": {"revert": True, "mutations": True, "repeat": 3},
                    "protected": ["tests/**"],
                    "criteria": [{"id": "C1", "label": "Show zero as 0%", "test": "test_zero_is_not_missing"},
                                 {"id": "C2", "label": "Show missing data", "test": "test_missing_value",
                                  "must_fail_on_base": False}]}, target.parent)
    return repo


if __name__ == "__main__":
    print(build(sys.argv[1]))
