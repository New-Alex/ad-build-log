"""The `ad-build-log` command.

    ad-build-log panel --db cards.sqlite --config checks.json [--port 8765]
    ad-build-log init [folder]
    ad-build-log compare FILE [--html FILE]
    ad-build-log client-cases [FILE]
    ad-build-log investigate --db cards.sqlite TASK [show|snapshot|import|github|replay]
    ad-build-log booking FOLDER [--add-test | --walkthrough]
    ad-build-log traps run
    ad-build-log --db cards.sqlite verify-history|certificate|adapter ...
    ad-build-log example C:\\ad-build-log-demo\\repo
    ad-build-log --db cards.sqlite create|check|status|close|summary|attach-log|attach-receipts|stats|resolve-stop ...
"""

from pathlib import Path
import sys
import shutil

from . import __version__

HERE = Path(__file__).resolve().parent
# Installed, the folders sit inside the package; in a clone they sit next to it.
ROOT = HERE if (HERE / "core").is_dir() else HERE.parent
USAGE = __doc__.split("\n", 2)[2]


def require_git(parser):
    if not shutil.which("git"):
        parser.error("Git is required. Install Git, reopen your terminal and check git --version.")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print("usage:\n" + USAGE)
        return 0 if argv else 2
    if argv[0] == "--version":
        print(__version__)
        return 0
    for folder in ("core", "panel", "example"):
        sys.path.insert(0, str(ROOT / folder))
    if argv[:2] == ["traps", "run"]:
        sys.path.insert(0, str(ROOT / "traps"))
        import run
        return run.main(argv[2:])
    if argv[0] == "panel":
        import server
        return server.main(argv[1:], prog="ad-build-log panel") or 0
    if argv[0] in {"mcp", "mcp-config", "mcp-check"}:
        import mcp_server
        return mcp_server.main(argv[0], argv[1:])
    if argv[0] == "init":
        import project_setup
        return project_setup.main(argv[1:])
    if argv[0] == "client-cases":
        import client_cases
        return client_cases.main(argv[1:])
    if argv[0] == "compare":
        import pairs
        return pairs.main(argv[1:])
    if argv[0] == "investigate":
        import investigation
        return investigation.main(argv[1:])
    if argv[0] == "booking":
        import argparse
        import booking
        import subprocess
        import sqlite3
        from acceptance import Acceptance
        from contextlib import closing
        parser = argparse.ArgumentParser(prog="ad-build-log booking")
        parser.add_argument("folder", type=Path)
        sample = parser.add_mutually_exclusive_group()
        sample.add_argument("--add-test", action="store_true")
        sample.add_argument("--walkthrough", action="store_true")
        args = parser.parse_args(argv[1:])
        require_git(parser)
        try:
            if args.add_test:
                path = args.folder.resolve()
                app = Acceptance(path.with_name(path.name + ".cards.sqlite"))
                with closing(app.db):
                    if Path(app.task("BOOK")["repo"]) != path:
                        raise ValueError("Not the booking sample")
                    print(booking.add_example(app)["next"])
            else:
                repo = booking.demo(args.folder)
                if args.walkthrough:
                    booking.walkthrough(repo)
                print(f'Open with ad-build-log panel --db "{repo}.cards.sqlite"')
            return 0
        except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as error:
            print(error, file=sys.stderr)
            return 2
    if argv[0] == "example":
        import argparse
        import subprocess
        import make_example
        import languages
        parser = argparse.ArgumentParser(prog="ad-build-log example")
        parser.add_argument("directory")
        parser.add_argument("--lang", choices=("python", *languages.SAMPLES), default="python")
        args = parser.parse_args(argv[1:])
        require_git(parser)
        try:
            action = make_example.demo if args.lang == "python" else lambda path: languages.sample(path, args.lang)
            print(action(args.directory))
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            print(str(error), file=sys.stderr)
            return 2
        return 0
    import acceptance
    return acceptance.main(argv, prog="ad-build-log")
