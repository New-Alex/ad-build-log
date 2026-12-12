"""Promotion policy for a card and its changed paths."""

from fnmatch import fnmatchcase
import json
from pathlib import PureWindowsPath
import re

from check_evidence import read_json


LEVELS = ("low", "normal", "high")
PATHS = ("high_paths", "low_paths")
POLICY_BASIS = "promotion policy: low risk"


def level(value):
    if value not in LEVELS:
        raise ValueError("risk level: choose low, normal or high")
    return value


def pattern(value):
    if (not isinstance(value, str) or not value or value.startswith("/") or "\\" in value or "\0" in value
            or PureWindowsPath(value).drive or any(part in {"", ".", ".."} for part in value.split("/"))
            or any(ch in re.sub(r"\[(?:!|\^)?[^\[\]]+\]", "", value) for ch in "[]")):
        raise ValueError("risk paths: use a repository-relative glob such as migrations/**")
    return value


def parse(value):
    if not isinstance(value, dict) or set(value) - {"default", *PATHS}:
        raise ValueError("risk: expected default, high_paths or low_paths")
    result = {}
    if "default" in value:
        result["default"] = level(value["default"])
    for key in PATHS:
        if key in value:
            if not isinstance(value[key], list):
                raise ValueError(f"risk.{key}: expected a list of paths")
            result[key] = sorted({pattern(item) for item in value[key]})
    return result


def create(db, task, brief):
    config = read_json(task["config"])
    parse(config.get("risk", {}))
    raw = parse(brief.get("risk", {}))
    criteria = {item["id"]: level(item["risk"]) for item in brief["criteria"] if "risk" in item}
    if raw or criteria:
        db.execute("INSERT INTO task_risk VALUES (?,?,?)", (task["id"], json.dumps(raw), json.dumps(criteria)))


def effective(db, task, criteria=None):
    default = parse(read_json(task["config"]).get("risk", {}))
    stored = db.execute("SELECT policy,criteria FROM task_risk WHERE task=?", (task["id"],)).fetchone()
    if not (default or stored):
        return None
    own, explicit = (json.loads(stored["policy"]), json.loads(stored["criteria"])) if stored else ({}, {})
    sources = {key: "brief" if key in own else "config" if key in default else "default"
               for key in ("default", *PATHS)}
    rules = {"default": "normal", "high_paths": [], "low_paths": [], **default, **own}
    if criteria is None:
        criteria = db.execute("SELECT id FROM criteria WHERE task=? ORDER BY rowid", (task["id"],))
    levels = {row["id"]: {"level": explicit.get(row["id"], rules["default"]),
                          "source": "criterion" if row["id"] in explicit else sources["default"]}
              for row in criteria}
    return {**rules, "sources": sources, "criteria": levels}


def check_config(check, policy):
    if not policy:
        return check
    levels = {key: item["level"] for key, item in policy["criteria"].items()}
    signature = {}
    if any(value != "normal" for value in levels.values()):
        signature["criteria"] = levels
    if policy["high_paths"]:
        signature["high_paths"] = policy["high_paths"]
    if levels and all(value == "low" for value in levels.values()) and policy["low_paths"]:
        signature["low_paths"] = policy["low_paths"]
    return {**check, "risk": signature} if signature else check


def match(path, patterns):
    return any(fnmatchcase(path, glob) for glob in patterns)


def assess(policy, files, criteria):
    if policy is None:
        return None
    high = [item for item in files if match(item, policy["high_paths"])]
    outside = [item for item in files if not match(item, policy["low_paths"])]
    ready = (not high and not outside and bool(criteria) and
             all(item["state"] == "confirmed" and policy["criteria"][item["id"]]["level"] == "low"
                 for item in criteria))
    return {**policy, "high_files": high, "outside_low_paths": outside, "ready": ready}


def reasons(policy, criterion, files=None):
    if not policy:
        return {}
    high = (policy["high_files"] if files is None else
            [item for item in files if match(item, policy["high_paths"])])
    categories = {}
    if high:
        categories["high_risk_path"] = ", ".join(high)
    if policy["criteria"][criterion]["level"] == "high":
        categories["high_risk_criterion"] = "High risk: owner review required"
    return categories


def manual(criterion):
    return criterion["state"] == "protected" or (
        criterion["state"] == "confirmed" and bool(criterion.get("risk_reasons")))


def record(db, decision, policy):
    if policy:
        db.execute("INSERT INTO decision_risk VALUES (?,?)", (decision, json.dumps(policy, ensure_ascii=False)))


def summary(policy):
    lines = ["", "## Review policy", "",
             "- Default: " + policy["default"] + " (" + policy["sources"]["default"] + ")"]
    for ident, item in policy["criteria"].items():
        lines.append(f"- {ident}: {item['level']} ({item['source']})")
    if policy["high_files"]:
        lines.append("- High-risk files changed: " + ", ".join(policy["high_files"]))
    if policy["ready"]:
        lines.append("- Ready to accept by policy (low risk)")
    return lines
