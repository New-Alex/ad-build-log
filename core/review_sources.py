"""Read-only review inputs. External observations never become passing test results."""
import hashlib
import json
import re

import pr_check


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def text(value, limit=2000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"Expected text of 1 to {limit} characters")
    return value.strip()


def finding(rule, message, source, file="", line=None, state="question", test=None):
    if line is not None and (type(line) is not int or line < 1):
        raise ValueError("Expected a positive line number")
    return dict(rule=text(rule, 120), message=text(message), source=text(source, 120),
                file=text(file, 512) if file else "", line=line, state=state,
                test=text(test, 512) if test else None)


def merge(rows):
    unique = {}
    for row in rows:
        key = tuple(row[field] for field in ("rule", "message", "file", "line", "test", "state"))
        item = unique.setdefault(key, {**row, "sources": []})
        if row["source"] not in item["sources"]:
            item["sources"].append(row["source"])
    return list(unique.values())


def lint(rows):
    if not isinstance(rows, list):
        raise ValueError("Expected Ruff JSON array")
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("location"), dict):
            raise ValueError("Invalid Ruff entry")
        yield finding(row["code"] or "syntax", row["message"], "Ruff", row["filename"],
                      row["location"]["row"])


def diagnostics(events):
    """Process one session in order. Require comparable inputs for discrepancies."""
    if not isinstance(events, list):
        raise ValueError("Expected a session event array")
    previous, repeats, outstanding, expired = None, 0, False, False
    for event in events:
        if not isinstance(event, dict):
            raise ValueError("Invalid session event")
        kind = event.get("kind")
        if kind == "diff":
            if text(event["expected"]) != text(event["displayed"]):
                yield "diff", "Displayed patch differs from the selected snapshot"
        elif kind == "process":
            if not all(type(event.get(k)) is int for k in ("reported", "actual")):
                raise ValueError("Two integer exit codes required")
            if event["reported"] != event["actual"]:
                if text(event["environment"]) == text(event["reference_environment"]):
                    yield "exit", "Reported and observed exit codes differ"
                else:
                    yield "environment", "Different environments. Repeat under matching conditions"
        elif kind == "operation":
            outstanding, expired = True, False
            key = digest([text(event[k]) for k in ("operation", "arguments", "result", "files")])
            if event.get("poll"):
                previous, repeats = None, 0
                continue
            repeats = repeats + 1 if key == previous else 1
            previous = key
            if repeats == 3:
                yield "loop", "Three identical operations without observed progress"
        elif kind == "final":
            previous, repeats, outstanding, expired = None, 0, False, False
        elif kind == "timeout":
            if outstanding:
                expired = True
        else:
            raise ValueError("Unknown session event")
    if expired:
        yield "incomplete", "No final event before timeout"
    elif outstanding:
        yield "waiting", "Waiting for a final event"


def inputs(payload):
    if not isinstance(payload, dict):
        raise ValueError("Expected an object")
    if "ruff" in payload:
        existing = {(r["rule"], r["message"], r["file"], r["line"]) for r in lint(payload.get("baseline", []))}
        for row in lint(payload["ruff"]):
            key = row["rule"], row["message"], row["file"], row["line"]
            row["state"] = ("existing" if key in existing else "new" if "baseline" in payload else "uncompared")
            yield row
        return
    source = text(payload["source"], 120)
    if "events" in payload:
        for rule, message in diagnostics(payload["events"]):
            yield finding(rule, message, source, state="signal")
        return
    for row in payload.get("findings", [payload]):
        if not isinstance(row, dict):
            raise ValueError("Invalid finding")
        yield finding(row.get("rule", "claim"), row["message"], source,
                      row.get("file"), row.get("line"), test=row.get("test"))


URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/(pull|issues)/([1-9]\d{0,9})/?", re.ASCII)


def read(path):
    try:
        code, out, _ = pr_check.run_gh(["gh", "api", "--hostname", "github.com", "--method", "GET", path])
    except pr_check.PrError as error:
        raise ValueError(str(error)) from error
    if code:
        raise ValueError("GitHub unavailable. Check access, connection and rate limits, or use a saved review")
    return json.loads(out)


def pages(path, field=None):
    values = []
    for page in range(1, 6):
        data = read(path + f"?per_page=100&page={page}")
        batch = data[field] if field else data
        if not isinstance(batch, list):
            raise ValueError("Unexpected GitHub page")
        values.extend(batch)
        if len(batch) < 100:
            return values, False
    return values, True


def github(url):
    match = URL.fullmatch(text(url, 300))
    if not match or any(x in (".", "..") for x in match[1].split("/")):
        raise ValueError("Paste a GitHub pull request or issue URL")
    repo, kind, number = match.groups()
    root = "repos/" + repo
    result = {"url": f"https://github.com/{repo.lower()}/{kind}/{number}", "warnings": []}
    if kind == "issues":
        item = read(f"{root}/issues/{number}")
        result.update(title=item["title"], description=(item.get("body") or "")[:4000])
        if not item.get("pull_request"):
            events, limited = pages(f"{root}/issues/{number}/timeline")
            result["linked"] = sorted({obj["html_url"] for event in events
                                       if (obj := ((event.get("source") or {}).get("issue") or {}))
                                       and obj.get("pull_request")})
            if limited:
                result["warnings"].append("Issue timeline truncated")
            return result
    path = f"{root}/pulls/{number}"
    pr = read(path)
    head, base = pr["head"]["sha"], pr["base"]["sha"]
    result.update(title=pr["title"], head=head, base=base, merged=bool(pr["merged"]),
                  branch=pr["head"]["ref"], fork=(pr["head"].get("repo") or {}).get("full_name"))
    result["merge_base"] = read(f"{root}/compare/{base}...{head}")["merge_base_commit"]["sha"]
    for name, endpoint, field in [("files", path + "/files", None), ("reviews", path + "/reviews", None),
                                  ("comments", path + "/comments", None),
                                  ("checks", f"{root}/commits/{head}/check-runs", "check_runs"),
                                  ("statuses", f"{root}/commits/{head}/statuses", None)]:
        rows, limited = pages(endpoint, field)
        if limited:
            result["warnings"].append(name + " truncated")
        result[name] = []
        for row in rows:
            if name == "files":
                patch = row.get("patch", "")
                if not patch or len(patch) > 12000:
                    result["warnings"].append("Incomplete patch: " + row["filename"])
                result[name].append(dict(file=row["filename"], patch=patch[:12000]))
            elif name in ("reviews", "comments"):
                result[name].append(dict(file=row.get("path"), line=row.get("line"), text=(row.get("body") or "")[:2000],
                                         state=row.get("state"), stale=row.get("commit_id") != head))
            else:
                stale = row.get("head_sha", row.get("sha")) != head
                result[name].append(dict(name=row.get("name") or row.get("context"), stale=stale,
                                         result=row.get("conclusion") or row.get("status") or row.get("state")))
    if len(result["files"]) != pr["changed_files"]:
        result["warnings"].append("File list incomplete")
    if not result["checks"] and not result["statuses"]:
        result["warnings"].append("No CI results")
    if any(c["stale"] for c in result["checks"] + result["statuses"]):
        result["warnings"].append("CI belongs to another revision")
    latest = read(path)
    if (latest["head"]["sha"], latest["base"]["sha"]) != (head, base):
        raise ValueError("The pull request changed while reading. Import again")
    return result
