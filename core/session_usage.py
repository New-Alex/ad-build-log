
"""Read usage and turn boundaries from local session logs."""

from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys

from usage_ledger import GENERATION


COUNT_KEYS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
              "output_tokens", "reasoning_output_tokens")
ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
LABEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/@+~-]{0,159}")


def label(value):
    return value if isinstance(value, str) and LABEL.fullmatch(value) else None


def obj(value):
    return value if isinstance(value, dict) else {}


def add(previous, update):
    total = dict(previous or {})
    for key, number in update.items():
        if type(number) is int:
            total[key] = total.get(key, 0) + number
    return total


def difference(after, before):
    return {key: value - (before or {}).get(key, 0) for key, value in after.items()
            if type(value) is int}


def counts(raw):
    result = {key: raw[key] for key in COUNT_KEYS
              if type(raw.get(key)) is int and raw[key] >= 0}
    return result if {"input_tokens", "output_tokens"} <= result.keys() else None


def claude_counts(message):
    raw = obj(message.get("usage"))
    selected = {key: raw.get(key) for key in ("input_tokens", "output_tokens")}
    if any(type(x) is not int or x < 0 for x in selected.values()):
        return None
    for source, destination in (("cache_read_input_tokens", "cached_input_tokens"),
                                ("cache_creation_input_tokens", "cache_write_input_tokens")):
        value = raw.get(source)
        if type(value) is int and value >= 0:
            selected[destination] = value
            selected["input_tokens"] += value
    thinking = obj(raw.get("output_tokens_details")).get("thinking_tokens")
    if type(thinking) is int and thinking >= 0:
        selected["reasoning_output_tokens"] = thinking
    # Claude's OpenRouter stream can contain complete-looking zero placeholders.
    return selected if any(selected.values()) else None


def rate_limits(value):
    slots = []
    for name in ("primary", "secondary"):
        slot = obj(obj(value).get(name))
        used, minutes, reset = (slot.get(k) for k in ("used_percent", "window_minutes", "resets_at"))
        if (type(used) in (int, float) and 0 <= used <= 100 and math.isfinite(used)
                and type(minutes) is int and minutes > 0):
            slots.append({"used_percent": used, "window_minutes": minutes,
                          "resets_at": reset if type(reset) is int else None})
    return slots


def source_dir(name):
    home = Path.home()
    if name == "cursor":
        if sys.platform == "darwin":
            root = home / "Library" / "Application Support"
        elif os.name == "nt":
            root = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
        else:
            root = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
        return (root / "Cursor").expanduser().resolve()
    settings = {"codex": ("CODEX_HOME", ".codex"), "claude": ("CLAUDE_CONFIG_DIR", ".claude"),
                "gemini": ("GEMINI_CLI_HOME", ".gemini")}
    setting, default = settings[name]
    if name == "gemini":
        home = Path(os.environ.get(setting) or home).expanduser()
        return (home / default).resolve()
    return Path(os.environ.get(setting) or home / default).expanduser().resolve()


def find_session(name, ident):
    if name not in {"codex", "claude"} or not isinstance(ident, str) or not ID.fullmatch(ident):
        return None
    base = source_dir(name)
    candidates = ((base / "sessions").glob(f"*/*/*/rollout-*-{ident}.jsonl") if name == "codex"
                  else (base / "projects").glob(f"*/{ident}.jsonl"))
    paths = {path.resolve() for path in candidates if path.is_file() and path.resolve().is_relative_to(base)}
    return next(iter(paths)) if len(paths) == 1 else None


class SessionUsage:
    def __init__(self, protocol, saved=None, since=None, expected_id=None, expected_cwd=None, records=None):
        self.protocol = protocol
        self.records = records
        self.data = saved if saved is not None else {
            "id": None, "verified": not expected_id, "since": since, "accepted": not since,
            "usage": None, "absolute": None, "baseline": None, "turns": [],
            "open": False, "turn": 0, "limits": [], "model": None, "provider": None,
            "pending": {}, "finished": None, "message_turns": {}, "provider_not_reported": False,
            "by_model": {}, "current_models": {}, "seen_turns": {}, "last": None,
        }
        self.expected_id, self.expected_cwd = expected_id, expected_cwd
        self.checked_cwd = None

    def record(self, provider, scope, ident, model, usage, at, *, revise=False):
        if self.records is not None:
            self.records.append((provider, scope, ident, model, usage, at, self.protocol, revise))

    def header(self, ident, cwd):
        data = self.data
        if isinstance(ident, str):
            if self.expected_id and ident != self.expected_id:
                raise ValueError("Session id does not match the main log")
            if data["id"] and ident != data["id"]:
                raise ValueError("Session id changed")
            data["id"] = ident
        if self.expected_cwd and isinstance(cwd, str) and cwd != self.checked_cwd:
            if Path(cwd).resolve() != Path(self.expected_cwd).resolve():
                raise ValueError("Session folder does not match the card")
            self.checked_cwd = cwd
        if self.checked_cwd:
            data["verified"] = data["id"] == self.expected_id

    def eligible(self, event):
        data = self.data
        if not data["verified"]:
            return False
        if not data["accepted"]:
            try:
                at = datetime.fromisoformat(event.get("timestamp", ""))
                lower = datetime.fromisoformat(data["since"])
                if at.tzinfo is None or at < lower:
                    return False
            except (TypeError, ValueError):
                return False
            data["accepted"] = True
            data["baseline"] = data["absolute"]
        return True

    def open_turn(self):
        data = self.data
        if not data["open"]:
            data["turn"] += 1
            data["open"] = True
            data["finished"] = None

    def finish(self, at, status, model=None, usage=None):
        data = self.data
        if not data["open"]:
            return
        data["open"] = False
        data["finished"] = status
        data["turns"].append({"usage": usage, "total": data["usage"], "at": at, "model": model})

    def add_model_delta(self, model, delta):
        data = self.data
        key = model or ""
        data["by_model"][key] = add(data["by_model"].get(key), delta)

    def project(self, event):
        from adapters import REGISTRY
        return REGISTRY[self.protocol].session_reader(self, event)

    def codex(self, event):
        data = self.data
        kind, payload = event.get("type"), obj(event.get("payload"))
        subtype = payload.get("type")
        at = event.get("timestamp")
        if kind == "session_meta":
            self.header(payload.get("id") or payload.get("session_id"), payload.get("cwd"))
            data["provider"] = label(payload.get("model_provider"))
            return None
        if kind not in {"event_msg", "turn_context"}:
            return None
        if kind == "event_msg" and subtype not in {"task_started", "task_complete", "turn_aborted", "token_count"}:
            return None
        eligible = self.eligible(event)
        if kind == "turn_context" and eligible:
            data["model"] = label(payload.get("model"))
            return None
        if subtype == "token_count":
            total = counts(obj(obj(payload.get("info")).get("total_token_usage")))
            limits = rate_limits(payload.get("rate_limits"))
            if eligible and limits:
                data["limits"] = limits
            if total is None:
                return "limits" if eligible and limits else None
            if data["absolute"] is not None and any(
                    value < data["absolute"].get(key, 0) for key, value in total.items()):
                return None
            if eligible:
                before = data["absolute"] or {}
                delta = difference(total, before)
                if any(delta.values()):
                    # Session totals include previous turns. Only attribute a delta to a known model.
                    data["usage"] = difference(total, data["baseline"])
                    turn = data["current_models"]
                    key = data["model"] or ""
                    turn[key] = add(turn.get(key), delta)
                    self.add_model_delta(data["model"], delta)
                    signature = hashlib.sha256(json.dumps(total, sort_keys=True).encode()).hexdigest()
                    self.record(data["provider"] or "Codex", data["id"], signature,
                                data["model"], delta, at)
                elif data["usage"] is None:
                    data["usage"] = difference(total, data["baseline"])
                data["last"] = at
            data["absolute"] = total
            return "usage" if eligible else None
        if not eligible:
            return None
        if subtype == "task_started":
            ident = payload.get("turn_id")
            if ident is not None and (not isinstance(ident, str) or ident in data["seen_turns"]):
                return None
            if data["open"]:
                self.finish(at, "incomplete", usage=self.codex_turn_usage())
            if isinstance(ident, str):
                data["seen_turns"][ident] = "open"
            data["pending"] = {"codex_turn": ident}
            data["current_models"] = {}
            data["model"] = None
            self.open_turn()
            return "started"
        if subtype in {"task_complete", "turn_aborted"}:
            ident = payload.get("turn_id")
            if not data["open"] or (ident and data["pending"].get("codex_turn") not in {None, ident}):
                return None
            if isinstance(ident, str):
                data["seen_turns"][ident] = "finished"
            status = "completed" if subtype == "task_complete" else "incomplete"
            model_turn = data["current_models"]
            this_model = next(iter(model_turn)) if len(model_turn) == 1 else None
            self.finish(at, status, this_model or None, self.codex_turn_usage())
            return "finished" if status == "completed" else "aborted"
        return None

    def codex_turn_usage(self):
        result = None
        for usage in self.data["current_models"].values():
            result = add(result, usage)
        return result

    def claude(self, event):
        data = self.data
        kind, message = event.get("type"), obj(event.get("message"))
        if kind not in {"user", "assistant"} or event.get("isSidechain"):
            return None
        ident = event.get("sessionId")
        self.header(ident, event.get("cwd"))
        if not self.eligible(event):
            if kind == "assistant" and isinstance(message.get("id"), str):
                data["message_turns"].setdefault(message["id"], {"historical": True})
            return None
        at = event.get("timestamp")
        if kind == "user":
            blocks = message.get("content")
            if not event.get("isMeta") and not event.get("toolUseResult") and (
                    isinstance(blocks, str) or isinstance(blocks, list) and
                    any(obj(block).get("type") in {"text", "image", "document"} for block in blocks) and
                    not any(obj(block).get("type") == "tool_result" for block in blocks)):
                if data["open"] and data["pending"]:
                    self.finish(at, "incomplete", usage=data["pending"].get("usage"))
                self.open_turn()
                data["pending"] = {"before": data["usage"], "usage": None}
                return "started"
            return None
        msg_id = message.get("id")
        if not isinstance(msg_id, str) or not msg_id or len(msg_id) > 200:
            return None
        model = label(message.get("model"))
        count = claude_counts(message)
        previously = data["message_turns"].get(msg_id)
        if previously and previously.get("historical"):
            return None
        if previously is None:
            if not data["open"]:
                self.open_turn()
                data["pending"] = {"before": data["usage"], "usage": None}
            previously = {"usage": None, "turn": data["turn"], "model": model}
            data["message_turns"][msg_id] = previously
        if count is not None and previously["usage"] != count:
            # A tool/text/thinking line for the same request can revise its usage.
            delta = difference(count, previously["usage"])
            data["usage"] = add(data["usage"], delta)
            self.add_model_delta(previously["model"], delta)
            for index in range(previously["turn"] - 1, len(data["turns"])):
                row = data["turns"][index]
                row["total"] = add(row["total"], delta)
                if index == previously["turn"] - 1:
                    row["usage"] = add(row["usage"], delta)
                data["turns"][index] = row
            if previously["turn"] == data["turn"] and data["open"]:
                data["pending"]["usage"] = add(data["pending"].get("usage"), delta)
            previously["usage"] = count
            data["message_turns"][msg_id] = previously
            generation = event.get("requestId") or event.get("request_id")
            is_gateway = isinstance(generation, str) and GENERATION.fullmatch(generation)
            self.record("OpenRouter" if is_gateway else "Claude Code", "" if is_gateway else data["id"],
                        generation if is_gateway else msg_id, previously["model"], count, at,
                        revise=not is_gateway)
            data["last"] = at
        elif count is None and isinstance(message.get("usage"), dict):
            data["provider_not_reported"] = True
        if previously["turn"] == data["turn"] and data["open"]:
            data["model"] = model or data["model"]
            if message.get("stop_reason") in {"end_turn", "stop_sequence", "max_tokens", "refusal"}:
                self.finish(at, "completed", model, data["pending"].get("usage"))
                return "finished"
        return "usage"

    def public(self):
        d = self.data
        return {"usage": d["usage"], "turn": d["turn"], "open": d["open"], "model": d["model"],
                "provider": d["provider"], "limits": d["limits"], "at": d["last"],
                "by_model": [{"model": model or None, "usage": usage}
                             for model, usage in d["by_model"].items()],
                "not_reported": d["provider_not_reported"] and d["usage"] is None}
