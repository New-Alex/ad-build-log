"""Replay normalized client observations without executing client commands."""
from review_sources import diagnostics, digest, text

CASES = {
    "codex-diff": ("openai/codex/issues/40830", "diff"),
    "claude-exit": ("anthropics/claude-code/issues/22105", "exit"),
    "gemini-final": ("google-gemini/gemini-cli/issues/25828", "incomplete"),
    "grok-loop": ("xai-org/plugin-marketplace/issues/1655", "loop"),
    "gemini-start": ("google-gemini/gemini-cli/issues/21623", "startup"),
}


def observe(rule, side):
    if not isinstance(side, dict):
        raise ValueError("Expected an observation")
    for key in ("version", "branch", "environment", "method", "input"):
        text(side[key])
    origin = side["origin"]
    if origin not in ("local", "reported", "simulation"):
        raise ValueError("Unknown origin")
    events = side["events"]
    if rule == "startup":
        if side["input"] != "--version" or len(events) != 1:
            raise ValueError("Supply a single --version observation")
        event, = events
        if not isinstance(event, dict):
            raise ValueError("Expected a version event")
        elapsed = event["ms"]
        if type(elapsed) is not int or elapsed <= 0:
            raise ValueError("Elapsed milliseconds required")
        if event["kind"] == "timeout":
            return "reproduced" if elapsed >= 20000 else "inconclusive"
        if event["kind"] != "version" or event["output"] != side["version"]:
            return "inconclusive"
        return "reproduced" if elapsed >= 20000 else "not reproduced"
    flags = {k for k, _ in diagnostics(events)}
    kinds = [e["kind"] for e in events]
    if rule == "exit":
        if kinds != ["process"]:
            return "inconclusive"
        if text(events[0]["environment"]) != side["environment"] or text(
                events[0]["reference_environment"]) != side["environment"]:
            return "inconclusive"
    if rule == "diff" and kinds != ["diff"]:
        return "inconclusive"
    if rule in ("loop", "incomplete"):
        if "operation" not in kinds or kinds[0] != "operation" or any(
                k not in ("operation", "timeout", "final") for k in kinds) or "final" in kinds[:-1]:
            return "inconclusive"
        if rule not in flags and (kinds[-1] != "final" or rule == "loop" and kinds.count("operation") < 3):
            return "inconclusive"
    return "reproduced" if rule in flags else "not reproduced"


def replay(data):
    case = text(data["client_case"])
    if case not in CASES:
        raise ValueError("Unknown client case")
    link, rule = CASES[case]
    a = data["before"]
    first = observe(rule, a)
    result = dict(case=case, issue="https://github.com/" + link, before=first,
                  status=first, records=[a], input_hash=digest(a["input"]))
    if "after" in data:
        b = data["after"]
        last = observe(rule, b)
        result.update(after=last, records=[a, b])
        reasons = [k for k in ("input", "method", "environment", "origin") if a[k] != b[k]]
        reference = {"diff": "expected", "exit": "actual"}.get(rule)
        if reference and "inconclusive" not in (first, last):
            if a["events"][0][reference] != b["events"][0][reference]:
                reasons.append(reference)
        if reasons:
            result.update(status="incomparable", reasons=reasons)
        elif "inconclusive" in (first, last):
            result.update(status="inconclusive")
        elif first == last:
            result.update(status="unchanged")
        elif (a["version"], a["branch"]) == (b["version"], b["branch"]):
            result.update(status="unstable")
        else:
            result.update(status="no longer reproduced" if last == "not reproduced" else "new signal")
    return result


def main(argv):
    import argparse
    import json
    from pathlib import Path
    import sys
    from pairs import parse
    p = argparse.ArgumentParser(prog="ad-build-log client-cases")
    p.add_argument("file", type=Path, nargs="?")
    args = p.parse_args(argv)
    if not args.file:
        print(json.dumps(CASES, indent=2))
        return 0
    try:
        if args.file.stat().st_size > 2_000_000:
            raise ValueError("Limit 2 MB")
        result = replay(parse(args.file.read_text("utf-8-sig")))
        print(json.dumps(result, indent=2))
        return 0
    except (KeyError, ValueError, TypeError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 2
