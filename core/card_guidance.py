"""Shared next action and acceptance explanation for CLI and browser."""
from review_reasons import categories
from risk import manual


def explain(report):
    reasons = []
    criteria = report["criteria"]
    latest = report["attempts"][-1] if report["attempts"] else None
    if blocker := report["tree_blocker"]:
        action = "check-window"
        label = "Open check window"
        message = ("A check is running" if blocker["status"] == "running"
                   else "Confirm that the previous check stopped")
        reasons.append(dict(reason=message, action=label, attempt=blocker["id"]))
    elif report["closed"]:
        return {"action": "handoff", "label": "Hand off", "reasons": []}
    elif waiting := next((item for item in criteria if item.get("pending_test")), None):
        action, label = "write-test", f"Write or link the test for {waiting['id']}"
    elif any(item["state"] not in {"confirmed", "protected"} for item in criteria):
        action, label = "check", "Run check"
    elif waiting := next((item for item in criteria if manual(item)), None):
        action, label = "manual", f"Mark {waiting['id']} manually"
    elif (report.get("risk") or {}).get("ready"):
        action, label = "policy", "Accept by policy"
    else:
        action, label = "accept", "Accept"
    for item in criteria:
        detail = (item.get("evidence") or {}).get("details", {})
        if item.get("pending_test"):
            values = {"test_not_written": "Test not written yet"}
            step = "Write or link the test"
        elif item["state"] in {"unchecked", "stale", "failed"}:
            values = {"check_required": item["reason"] or "Run a check on this version"}
            step = "Run check"
        elif manual(item):
            values = {**categories(True, detail, item["protected_files"], report["test_comparison"] or {}),
                      **item.get("risk_reasons", {})}
            base = detail.get("base", {})
            if "base_unavailable" in values and base.get("problem") == values.get("base_list_unavailable"):
                values.pop("base_list_unavailable", None)
            step = "Review the evidence and record your decision"
        else:
            continue
        source = detail.get("location")
        files = item["protected_files"] or item["changed_since"]
        entry = {"criterion": item["id"], "action": step, "attempt": latest and latest["id"],
                 "file": files[0] if files else source.rsplit(":", 1)[0] if source else None,
                 "test": item["test"]}
        for category, reason in (values or {"other": item["reason"]}).items():
            reasons.append({**entry, "category": category, "reason": reason or "Review the criterion"})
    review = report.get("collaboration", {})
    if review.get("waiting"):
        reasons.append({"category": "review_disagreement", "reason": review["message"],
                        "action": "Review the findings and record an owner decision"})
    policy = report.get("risk") or {}
    for message in policy.get("policy_blockers", [policy.get("policy_blocker")]):
        if message and message != review.get("message"):
            category = "run_failures" if message == policy.get("check_policy_blocker", policy.get("policy_blocker")) else "policy_blocker"
            reasons.append({"category": category, "reason": message,
                            "action": "Resolve the issue or review and accept manually",
                            "attempt": latest and latest["id"]})
    return {"action": action, "label": label, "reasons": reasons}


def text(report):
    explanation = explain(report)
    return "\n".join([explanation["label"], *(
        f"{entry.get('criterion', 'Card')}: {entry['reason']} · {entry['action']}"
        + (f" · {entry['test']}" if entry.get("test") else "")
        for entry in explanation["reasons"]
    )])
