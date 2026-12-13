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
    adapters = commands.add_parser("adapter").add_subparsers(dest="action", required=True)
    enable = adapters.add_parser("enable")
    enable.add_argument("name", choices=["mco"])
    enable.add_argument("--manifest", required=True, type=Path)
    for action in ("status", "disable", "poll"):
        adapters.add_parser(action)
    commands.add_parser("publish-certificate").add_argument("task")
    history = commands.add_parser("verify-history")
    history.add_argument("task", nargs="?")
    cert = commands.add_parser("certificate")
    cert.add_argument("task", nargs="?")
    cert.add_argument("--format", choices=("html", "md", "json"), default="html")
    cert.add_argument("--verify", type=Path)
    cert.add_argument("--output", type=Path)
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
    for name in ("check", "status", "close", "summary", "why"):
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
    attach.add_argument("--role", choices=("executor", "reviewer", "arbiter"), default="executor")
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--db" in argv and 0 < argv.index("--db") < len(argv) - 1:
        i = argv.index("--db")
        argv = argv[i:i+2] + argv[:i] + argv[i+2:]
    args = parser.parse_args(argv)
    app = None
    try:
        if args.command == "create":
            brief = json.loads(args.brief.read_text(encoding="utf-8-sig"), parse_float=Decimal)
            directory = args.brief.resolve().parent
            outside_repo(args.db, directory / require_text(brief["repo"], "repo"))
        app = Acceptance(args.db)
        if args.command == "adapter":
            import orchestrators
            if args.action == "enable":
                orchestrators.enable(app, args.name, args.manifest)
            elif args.action == "disable":
                orchestrators.disable(app)
            elif args.action == "poll":
                orchestrators.poll(app)
            print(json.dumps(orchestrators.status(app), ensure_ascii=False, indent=2))
            return 0
        if args.command == "publish-certificate":
            import github_delivery
            github_delivery.publish(app, args.task)
            print(json.dumps(app.snapshot(args.task)["publications"]))
            return 0
        if args.command == "verify-history":
            import history_chain
            with app.db:
                app.db.execute("BEGIN")
                print(json.dumps(history_chain.verify(app.db, args.task), indent=2))
            return 0
        if args.command == "certificate":
            import certificate
            if args.verify:
                print(certificate.verify(app, args.verify))
                return 0
            if not args.task:
                raise ValueError("Supply a card ID or --verify")
            content = certificate.render(certificate.export(app, args.task), args.format)
            if args.output:
                with args.output.open("x", encoding="utf-8") as stream:
                    stream.write(content)
            else:
                print(content)
            return 0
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
        elif args.command == "why":
            import card_guidance
            print(card_guidance.text(app.status(args.task)))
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
            import collaboration
            current = app.snapshot(args.task)["fingerprint"]
            if args.follow:
                import log_follow
                run, owner = log_follow.start(app, args.task, args.log, args.protocol, args.executor)
                with app.db:
                    collaboration.assign_run(app.db, args.task, run, current, args.role)
                log_follow.follow(app, args.task, run, owner)
            else:
                run = agent_log.attach(app, args.task, args.log, args.protocol, args.executor)
                with app.db:
                    collaboration.assign_run(app.db, args.task, run, current, args.role)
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
