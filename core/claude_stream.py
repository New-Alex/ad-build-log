"""Translate Claude Code stream-json messages into panel events."""

USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
                "cache_creation_input_tokens")
AUTH_ERRORS = {"authentication_failed", "oauth_org_not_allowed", "cloud_credential_error"}
QUOTA_ERRORS = {"rate_limit", "billing_error", "account_on_hold"}


def usage_from(event):
    raw = event.get("usage")
    if not isinstance(raw, dict) or any(type(raw.get(key)) is not int for key in USAGE_FIELDS[:2]):
        raise ValueError("usage needs integer input_tokens and output_tokens")
    counts = {key: raw.get(key) for key in USAGE_FIELDS}
    for key, value in counts.items():
        if value is None and key not in USAGE_FIELDS[:2]:
            continue
        if type(value) is not int or value < 0:
            raise ValueError(f"Invalid usage count: {key}")
    read = counts["cache_read_input_tokens"]
    created = counts["cache_creation_input_tokens"]
    return {
        **counts,
        "uncached_input_tokens": counts["input_tokens"],
        "input_tokens": counts["input_tokens"] + (read or 0) + (created or 0),
        **({"cached_input_tokens": read} if read is not None else {}),
    }


def translate(event):
    kind, subtype = event.get("type"), event.get("subtype")
    if not isinstance(kind, str) or not kind:
        raise ValueError("type must be a non-empty string")
    if kind == "system" and subtype == "init":
        session = event.get("session_id")
        if not isinstance(session, str) or not session:
            raise ValueError("system.init needs session_id")
        yield {"type": "thread.started", "thread_id": session}
    elif kind == "system" and subtype == "api_retry":
        yield {"type": "claude.retry", "message": (
            f"API retry {event.get('attempt', '?')}/{event.get('max_retries', '?')}"
            f" ({event.get('error', 'unknown')})"
        )}
    elif kind == "rate_limit_event":
        info = event.get("rate_limit_info")
        if not isinstance(info, dict):
            raise ValueError("rate_limit_event needs rate_limit_info")
        if info.get("status") == "rejected":
            yield {"type": "claude.diagnostic", "message": "rate_limit"}
        else:
            yield {"type": "claude.retry", "message": f"Rate limit status: {info.get('status', 'unknown')}"}
    elif kind == "assistant":
        if isinstance(event.get("error"), str) and not event.get("parent_tool_use_id"):
            yield {"type": "claude.diagnostic", "message": event["error"]}
        message = event.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            raise ValueError("assistant.message.content must be an array")
        if isinstance(message.get("usage"), dict) and not event.get("parent_tool_use_id"):
            try:
                usage = usage_from(message)
            except ValueError:
                usage = None
            if usage is not None:
                yield {"type": "claude.usage", "id": message.get("id"), "usage": usage}
        for block in message["content"]:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                yield {"type": "item.completed", "item": {"type": "agent_message", "text": block["text"]}}
            elif block.get("type") == "tool_use" and isinstance(block.get("name"), str):
                yield {"type": "item.started", "item": {"type": "command_execution",
                                                        "command": block["name"]}}
    elif kind == "auth_status" and isinstance(event.get("error"), str):
        yield {"type": "claude.diagnostic", "message": "authentication: " + event["error"]}
    elif kind == "result":
        is_error = event.get("is_error")
        if type(is_error) is not bool or not isinstance(subtype, str):
            raise ValueError("result needs subtype and boolean is_error")
        if subtype == "success" and not is_error:
            final = event.get("result")
            if not isinstance(final, str):
                raise ValueError("successful result needs a result string")
            yield {"type": "turn.completed", "usage": usage_from(event), "final_text": final}
        elif is_error or subtype.startswith("error_"):
            details = event.get("errors", [])
            if not isinstance(details, list) or any(not isinstance(item, str) for item in details):
                raise ValueError("result.errors must be an array of strings")
            if type(event.get("api_error_status")) is int:
                details = [f"HTTP {event['api_error_status']}", *details]
            if subtype == "error_max_budget_usd":
                details = ["quota: budget reached", *details]
            if isinstance(event.get("result"), str):
                details = [*details, event["result"]]
            # Runtime failures can arrive before any usage was recorded.
            try:
                usage = usage_from(event)
            except ValueError:
                usage = None
            yield {"type": "turn.failed", "error": {"message": " | ".join([subtype, *details])},
                   "usage": usage}
        else:
            raise ValueError(f"Unknown result subtype: {subtype}")
    elif kind != "user":
        yield {"type": f"claude.{kind}" + (f".{subtype}" if isinstance(subtype, str) else "")}
