"""Command-line entry points for the acceptance panel."""

import argparse
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import openrouter_usage
import cost_report
from acceptance import Acceptance
from check_evidence import (
    outside_repo,
    require_text,
)


def main(argv=None, prog=None):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog=prog, description="AD Build Log acceptance core")
    parser.add_argument("--db", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("create").add_argument("brief", type=Path)
    stats = commands.add_parser("stats")
    stats.add_argument("--since", metavar="YYYY-MM-DD")
    stats.add_argument("--until", metavar="YYYY-MM-DD")
    stats.add_argument("--by", choices=cost_report.GROUPS)
    stats.add_argument("--format", choices=("json", "csv"), default="json")
    attach = commands.add_parser("attach-log", help="attach a finished Codex or Claude Code log to a card")
    attach.add_argument("task")
    attach.add_argument("log", type=Path)
    from agent_log import PROTOCOLS
    attach.add_argument("--protocol", choices=PROTOCOLS, required=True)
    attach.add_argument("--executor", help="name used for prices in the config (default: the protocol)")
    attach.add_argument("--follow", action="store_true", help="follow the file while it is being written")
    receipt = commands.add_parser("attach-receipts", help="import OpenRouter generation receipts for a card")
    receipt.add_argument("task")
    receipt.add_argument("file", type=Path)
    for name in ("check", "status", "close", "summary"):
        command = commands.add_parser(name)
        command.add_argument("task")
        if name == "close":
            command.add_argument("--who", required=True)
            command.add_argument("--basis")
            command.add_argument("--by-policy", action="store_true")
            command.add_argument("--manual", action="append", default=[])
    release = commands.add_parser("resolve-stop")
    release.add_argument("attempt", type=int)
    release.add_argument("--who", required=True)
    release.add_argument("--basis", required=True)
    args = parser.parse_args(argv)
    app = None
    try:
        if args.command == "create":
            brief = json.loads(args.brief.read_text(encoding="utf-8-sig"), parse_float=Decimal)
            directory = args.brief.resolve().parent
            outside_repo(args.db, directory / require_text(brief["repo"], "repo"))
        app = Acceptance(args.db)
        if args.command == "create":
            print(app.create(brief, directory))
        elif args.command == "check":
            attempt = app.run(args.task)
            row = app.db.execute("SELECT * FROM attempts WHERE id=?", (attempt,)).fetchone()
            print(json.dumps(dict(row), ensure_ascii=False, indent=2))
            if row["status"] != "completed":
                return 2
            if row["exit_code"] or app.db.execute(
                "SELECT 1 FROM evidence WHERE attempt=? AND passed=0", (attempt,)
            ).fetchone():
                return 1
        elif args.command == "status":
            print(json.dumps(app.status(args.task), ensure_ascii=False, indent=2))
        elif args.command == "close":
            print(app.close(args.task, args.who, args.basis, args.manual, by_policy=args.by_policy))
        elif args.command == "stats":
            if args.by:
                with app.db:
                    app.db.execute("BEGIN")
                    result = cost_report.report(app.db, args.by, args.since, args.until)
                if args.format == "csv":
                    sys.stdout.reconfigure(newline="")
                    sys.stdout.write(cost_report.as_csv(result))
                else:
                    print(json.dumps(result, ensure_ascii=False, indent=2))
            elif args.format == "csv":
                raise ValueError("stats --format csv requires --by")
            else:
                print(json.dumps(app.stats(args.since, args.until), ensure_ascii=False, indent=2))
        elif args.command == "attach-receipts":
            app.task(args.task)
            print(json.dumps(openrouter_usage.attach(app.db, args.task, args.file), ensure_ascii=False, indent=2))
        elif args.command == "attach-log":
            import agent_log
            if args.follow:
                import log_follow
                run, owner = log_follow.start(app, args.task, args.log, args.protocol, args.executor)
                log_follow.follow(app, args.task, run, owner)
            else:
                run = agent_log.attach(app, args.task, args.log, args.protocol, args.executor)
            row = app.db.execute("SELECT id,executor,status,reason,usage FROM runs WHERE id=?", (run,)).fetchone()
            print(json.dumps(dict(row), ensure_ascii=False, indent=2))
        elif args.command == "resolve-stop":
            app.resolve_stop(args.attempt, args.who, args.basis)
        else:
            print(app.summary(args.task), end="")
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, subprocess.CalledProcessError) as error:
        print(str(error), file=sys.stderr)
        return 2
    finally:
        if app is not None:
            app.db.close()
    return 0
