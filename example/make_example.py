"""Build the sample Git repository: `main` with the bug and `fix` with the fix."""

from pathlib import Path
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
FILES = ("README.md", "progress.py", "tests/__init__.py", "tests/test_progress.py")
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


if __name__ == "__main__":
    print(build(sys.argv[1]))
