"""Read the state of a GitHub pull request with the owner's `gh` and judge it.

This module reads only. Optional delivery runs separately after owner acceptance.
A PR criterion passes when the PR is merged and every CI check on it succeeded.
"""

import json
import re
import shutil
import subprocess
import time

FIELDS = "state,mergedAt,mergeCommit,headRefOid,statusCheckRollup,url"
SPEC = re.compile(r"^(?:https://github\.com/)?([A-Za-z0-9-]{1,39})/([A-Za-z0-9._-]{1,100})"
                  r"(?:#|/pull/)([1-9]\d{0,9})/?$")
GOOD_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
TIMEOUT = 30
CACHE_SECONDS = 60
_cache = {}


class PrError(Exception):
    """gh is missing, not signed in, or returned something unreadable."""


def parse_spec(spec):
    """'owner/repo#12' or 'https://github.com/owner/repo/pull/12' -> (owner/repo, 12)."""
    match = SPEC.match(spec.strip()) if isinstance(spec, str) else None
    if not match:
        raise ValueError(f"pr: use owner/repo#N or https://github.com/owner/repo/pull/N, got {spec!r}")
    return f"{match.group(1)}/{match.group(2)}", int(match.group(3))


def command(spec):
    repo, number = parse_spec(spec)
    return ["gh", "pr", "view", str(number), "--repo", repo, "--json", FIELDS]


def run_gh(argv):
    """Run gh; return (exit code, stdout, stderr). Tests replace this function."""
    exe = shutil.which(argv[0])
    if exe is None:
        raise PrError("GitHub CLI (gh) was not found. Install it from https://cli.github.com "
                      "and sign in with `gh auth login`, then run the check again")
    try:
        result = subprocess.run([exe, *argv[1:]], capture_output=True, timeout=TIMEOUT,
                                stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as error:
        raise PrError(f"gh did not answer in {TIMEOUT} s") from error
    except OSError as error:
        raise PrError(f"gh could not start: {error}") from error
    return (result.returncode, result.stdout.decode("utf-8", errors="replace"),
            result.stderr.decode("utf-8", errors="replace"))


def read(spec):
    """Query the PR. Returns (argv, raw output, parsed data); raises PrError."""
    argv = command(spec)
    code, out, err = run_gh(argv)
    if code != 0:
        text = (err or out).strip()[:500] or f"exit code {code}"
        if re.search(r"auth login|not logged|authentication", text, re.I):
            text = "gh is not signed in. Run `gh auth login`. " + text
        raise PrError("gh failed: " + text)
    try:
        data = json.loads(out)
        if not isinstance(data, dict) or not isinstance(data.get("state"), str):
            raise ValueError("no state field")
    except ValueError as error:
        raise PrError(f"gh returned unreadable output: {error}") from error
    return argv, out, data


def check_name(item):
    return str(item.get("name") or item.get("context") or item.get("workflowName") or "check")


def check_result(item):
    """(name, label, passed) for one statusCheckRollup entry."""
    name = check_name(item)
    if item.get("__typename") == "StatusContext" or "context" in item:
        state = str(item.get("state") or "UNKNOWN").upper()
        return name, state, state == "SUCCESS"
    status = str(item.get("status") or "UNKNOWN").upper()
    if status != "COMPLETED":
        return name, status, False
    conclusion = str(item.get("conclusion") or "UNKNOWN").upper()
    return name, conclusion, conclusion in GOOD_CONCLUSIONS


def judge(data):
    """Evidence details and whether the criterion passes."""
    rollup = data.get("statusCheckRollup") or []
    if not isinstance(rollup, list):
        rollup = []
    checks = [check_result(item) for item in rollup if isinstance(item, dict)]
    merge = data.get("mergeCommit") or {}
    details = {
        "pr": data.get("url"), "state": data["state"], "merged_at": data.get("mergedAt"),
        "head": data.get("headRefOid"), "merge_commit": merge.get("oid") if isinstance(merge, dict) else None,
        "checks": [{"name": name, "result": label, "passed": ok} for name, label, ok in checks],
    }
    failed = [f"{name} {label}" for name, label, ok in checks if not ok]
    if data["state"] != "MERGED":
        reason = f"PR is {data['state'].lower()}, not merged"
    elif not checks:
        reason = "PR has no CI checks"
    elif failed:
        reason = "CI not green: " + ", ".join(failed[:8]) + (f" and {len(failed) - 8} more" if len(failed) > 8 else "")
    else:
        reason = None
    details["reason"] = reason
    return details, reason is None


def evidence(spec):
    """Full evidence for a check attempt: (details, raw output, passed). Errors become a failed result."""
    argv = command(spec)
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        argv, raw, data = read(spec)
    except PrError as error:
        return {"pr": spec, "command": argv, "at": at, "error": str(error), "reason": str(error)}, "", False
    details, passed = judge(data)
    details.update(command=argv, at=at, spec=spec)
    _cache[spec] = (time.monotonic(), details)
    return details, raw, passed


def current(spec, fresh=False):
    """Head and merge commit now, for staleness. Raises PrError.

    The panel asks often, so answers and errors are kept for a minute; closing a card asks fresh.
    """
    cached = _cache.get(spec)
    if not fresh and cached and time.monotonic() - cached[0] < CACHE_SECONDS:
        if isinstance(cached[1], PrError):
            raise cached[1]
        return cached[1]
    try:
        _, _, data = read(spec)
    except PrError as error:
        _cache[spec] = (time.monotonic(), error)
        raise
    details, _ = judge(data)
    _cache[spec] = (time.monotonic(), details)
    return details


def changed(old, new):
    """What changed on GitHub since the recorded check, as a list of short notes.

    A fresh verdict that no longer passes (red, pending or no CI on the same commits) counts too.
    """
    notes = []
    for key, label in (("head", "head commit"), ("merge_commit", "merge commit"), ("state", "state")):
        if old.get(key) != new.get(key):
            notes.append(f"PR {label} {str(old.get(key))[:12]} → {str(new.get(key))[:12]}")
    if new.get("reason"):
        notes.append(f"now: {new['reason']}")
    return notes
