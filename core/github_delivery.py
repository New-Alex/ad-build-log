"""Optional owner-configured delivery. Never pass local transcripts to gh."""
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess

import certificate
import pr_check


class MissingGitHubCLI(ValueError):
    pass


def api(method, path, body=None):
    gh = shutil.which("gh")
    if not gh:
        raise MissingGitHubCLI("GitHub CLI (gh) is unavailable. Install it and sign in to publish.")
    args = [gh, "api", "--hostname", "github.com", "--method", method, path]
    if body is not None:
        args += ["--input", "-"]
    result = subprocess.run(args, input=json.dumps(body).encode() if body else b"",
                            capture_output=True, timeout=30, check=True)
    return json.loads(result.stdout)


def record(app, task, target, kind, ident, result):
    with app.db:
        app.db.execute("INSERT INTO publications VALUES(NULL,?,?,?,?,?,?)",
                       (task, datetime.now(timezone.utc).isoformat(), target, kind, ident, result))


def publish(app, task):
    source = Path(app.task(task)["config"])
    try:
        config = json.loads(source.read_text(encoding="utf-8-sig")).get("github")
    except (OSError, ValueError):
        return
    if not isinstance(config, dict):
        return
    enabled = [k for k in ("comment", "check_run") if config.get(k) is True]
    if not enabled:
        return
    try:
        data = certificate.export(app, task)
        targets = {row["pr"] for row in data["criteria"] if row.get("pr")}
        spec = config.get("pr") or (targets.pop() if len(targets) == 1 else None)
        repo, n = pr_check.parse_spec(spec)
        target = f"{repo}#{n}"
        base = f"repos/{repo}"
        sha = data["commit"]
        if not data["accepted"] or api("GET", f"{base}/pulls/{n}")["head"]["sha"] != sha:
            raise ValueError("Unverified revision")
        from check_evidence import git
        if git(Path(app.task(task)["repo"]), "status", "--porcelain"):
            raise ValueError("Uncommitted changes")
    except MissingGitHubCLI as error:
        record(app, task, "", "preflight", None, str(error))
        return
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
        record(app, task, "", "preflight", None, "Delivery failed. Check gh, PR head and clean checkout")
        return
    count = sum(c["state"] == "confirmed" for c in data["criteria"])
    name = f"AD Build Log: {count}/{len(data['criteria'])} criteria verified"
    lines = ["### " + name, "Criterion | Status", "--- | ---"]
    import re
    for c in data["criteria"]:
        safe_id = re.sub(r"[^a-zA-Z0-9_.-]", "_", c["id"])[:100]
        lines.append(f"`{safe_id}` | {c['state']}")
    lines += ["", "    Commit " + sha, "    Fingerprint " + data["fingerprint"],
              "    History " + data["history"]]
    text = "\n".join(lines)
    for kind in enabled:
        key = target if kind == "comment" else target + "@" + sha
        last = app.db.execute("""SELECT remote FROM publications WHERE task=? AND target=?
            AND kind=? AND remote IS NOT NULL ORDER BY id DESC LIMIT 1""", (task, key, kind)).fetchone()
        if kind == "comment":
            route = f"issues/comments/{last[0]}" if last else f"issues/{n}/comments"
            body = {"body": text}
        else:
            route = f"check-runs/{last[0]}" if last else "check-runs"
            body = {"name": name, "status": "completed", "conclusion": "success",
                    "output": {"title": name, "summary": text}}
            if not last:
                body["head_sha"] = sha
        try:
            response = api("PATCH" if last else "POST", base + "/" + route, body)
            ident = int(response["id"])
        except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
            record(app, task, key, kind, None, "Delivery failed. Check gh permissions")
        else:
            record(app, task, key, kind, ident, "Delivered")
