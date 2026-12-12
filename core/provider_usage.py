
"""Normalize local provider usage without storing prompts, outputs or credentials."""

from decimal import Decimal, InvalidOperation
import hashlib
import json
import re

from session_usage import add, label, obj
import usage_ledger as ledger
from usage_ledger import GENERATION


CURRENCY = re.compile(r"[A-Z]{3}")


def request_key(provider, scope, ident):
    return json.dumps([provider.lower(), scope, ident], separators=(",", ":"))


def count(value):
    return value if type(value) is int and value >= 0 else None


def present(**kwargs):
    return {name: value for name, value in kwargs.items() if value is not None}


def charge(amount, currency):
    if not isinstance(currency, str) or not CURRENCY.fullmatch(currency):
        raise ValueError("A reported charge needs a three-letter currency")
    if type(amount) not in (str, int, float, Decimal):
        raise ValueError("Invalid reported charge")
    try:
        value = Decimal(str(amount))
    except InvalidOperation:
        raise ValueError("Invalid reported charge") from None
    if not value.is_finite() or value < 0 or (value and abs(value.adjusted()) > 100):
        raise ValueError("Invalid reported charge")
    return [currency, str(value if value else Decimal(0))]


def usage_counts(raw, format_name):
    if format_name == "google":
        entered = count(raw.get("promptTokenCount"))
        output = count(raw.get("candidatesTokenCount"))
        cached = count(raw.get("cachedContentTokenCount"))
        thoughts = count(raw.get("thoughtsTokenCount"))
        tool = count(raw.get("toolUsePromptTokenCount"))
        write = None
        entered = (entered + (tool or 0)) if entered is not None else None
        output = (output + (thoughts or 0)) if output is not None else None
    elif format_name == "messages":
        entered, output = count(raw.get("input_tokens")), count(raw.get("output_tokens"))
        cached = count(raw.get("cache_read_input_tokens"))
        write = count(raw.get("cache_creation_input_tokens"))
        thoughts = count(obj(raw.get("output_tokens_details")).get("thinking_tokens"))
        if entered is not None:
            entered += (cached or 0) + (write or 0)
    else:
        entered = count(raw.get("prompt_tokens", raw.get("input_tokens")))
        output = count(raw.get("completion_tokens", raw.get("output_tokens")))
        extra_in = obj(raw.get("prompt_tokens_details", raw.get("input_tokens_details")))
        extra_out = obj(raw.get("completion_tokens_details", raw.get("output_tokens_details")))
        cached = count(extra_in.get("cached_tokens", raw.get("prompt_cache_hit_tokens")))
        write = count(extra_in.get("cache_write_tokens"))
        thoughts = count(extra_out.get("reasoning_tokens"))
    return present(input_tokens=entered, output_tokens=output, cached_input_tokens=cached,
                   cache_write_input_tokens=write, reasoning_output_tokens=thoughts)


class Meter:
    def __init__(self, protocol, saved=None):
        from adapters import REGISTRY
        self.protocol = protocol
        self.adapter = REGISTRY[protocol]
        self.data = saved if saved is not None else {"requests": {}, "session": None, "message": None,
                                                      "open": False, "model": None, "last": None}
        self.requests = self.data["requests"]

    def record(self, provider, ident, model, usage, billed=None, funding=None, scope=None):
        if not provider or not isinstance(ident, str) or not 0 < len(ident) <= 240 or not model:
            raise ValueError("Usage needs an identified request, model and provider")
        if provider.lower() == "openrouter" and GENERATION.fullmatch(ident):
            # The same request may also be in a Claude log. Its generation receipt owns the charge.
            scope, billed = None, None
        key = request_key(provider, scope, ident)
        value = {"provider": provider, "model": model, "usage": usage, "charge": billed, "funding": funding}
        old = self.requests.get(key)
        if old and not self.adapter.snapshot_identity:
            if (old["model"] != model or old["charge"] and billed and old["charge"] != billed
                    or any(k in usage and usage[k] != v for k,v in old["usage"].items())):
                raise ValueError("A repeated request disagrees with its recorded usage")
            value["charge"] = billed or old["charge"]
            value["funding"] = funding or old["funding"]
            value["usage"] = {**old["usage"], **usage}
        self.requests[key] = value
        self.data["model"] = model

    def bind(self, id_value):
        if not isinstance(id_value, str) or not 0 < len(id_value) <= 200:
            raise ValueError("Missing session or conversation ID")
        if self.data["session"] not in (None, id_value):
            raise ValueError("The selected file belongs to a different session")
        self.data["session"] = id_value

    def gemini(self, event):
        if "sessionId" in event:
            self.bind(event["sessionId"])
            if not isinstance(event.get("messages", []), list):
                raise ValueError("Gemini messages must be an array")
            for message in event.get("messages", []):
                self.gemini(obj(message))
            return
        if isinstance(event.get("$set"), dict):
            self.gemini({**event["$set"], "sessionId":event["$set"].get("sessionId") or self.data["session"]})
            return
        kind = event.get("type")
        if kind == "user":
            self.data["open"] = True
        if kind == "gemini":
            raw = obj(event.get("tokens"))
            translated = usage_counts({
                "promptTokenCount":raw.get("input"), "cachedContentTokenCount":raw.get("cached"),
                "candidatesTokenCount":raw.get("output"), "toolUsePromptTokenCount":raw.get("tool"),
                "thoughtsTokenCount":raw.get("thoughts"),
            }, "google")
            if translated and self.data["session"]:
                self.record("Gemini CLI", event.get("id"), label(event.get("model")), translated,
                            scope=self.data["session"])
            self.data["open"] = bool(event.get("toolCalls"))
            self.data["last"] = event.get("timestamp") if isinstance(event.get("timestamp"),str) else None

    def cursor(self, envelope):
        events=envelope.get("usageEvents")
        if events is not None:
            if not isinstance(events,list):
                raise ValueError("Cursor usageEvents must be an array")
            ids={e.get("conversationId") for e in events if isinstance(e,dict) and isinstance(e.get("conversationId"),str)}
            ident = envelope.get("conversationId") or (next(iter(ids)) if len(ids) == 1 else None)
            if not isinstance(ident,str) or any(not isinstance(e,dict) or e.get("conversationId")!=ident for e in events):
                raise ValueError("Choose usage for one Cursor conversation")
            self.bind(ident)
            keys=set()
            for event in events:
                key = self.cursor(obj(event))
                if key in keys and not obj(event).get("id") and not obj(event).get("requestId"):
                    raise ValueError("Cursor rows lack unique event IDs")
                keys.add(key)
            return None
        self.bind(envelope.get("conversationId"))
        model=label(envelope.get("model"))
        raw=obj(envelope.get("tokenUsage"))
        uncached,write,cached=(count(raw.get(name)) for name in ("inputTokens","cacheWriteTokens","cacheReadTokens"))
        total=sum(x or 0 for x in (uncached,write,cached)) if all(x is not None for x in (uncached,write,cached)) else None
        usage=present(input_tokens=total, output_tokens=count(raw.get("outputTokens")),
                      cached_input_tokens=cached, cache_write_input_tokens=write)
        billed=None
        funding="included" if envelope.get("isChargeable") is False and "included" in str(envelope.get("kind","")).lower() else None
        if envelope.get("isChargeable") is True and envelope.get("chargedCents") is not None:
            try:
                billed=charge(Decimal(str(envelope["chargedCents"]))/100,"USD")
            except InvalidOperation:
                raise ValueError("Invalid Cursor charge") from None
        ident=envelope.get("id") or envelope.get("requestId")
        if not ident:
            if not isinstance(envelope.get("timestamp"), (str,int)):
                raise ValueError("Cursor row needs an ID or timestamp")
            material=json.dumps([envelope["timestamp"],model,raw,billed,envelope.get("kind")],sort_keys=True,default=str)
            ident=hashlib.sha256(material.encode()).hexdigest()
        self.record("Cursor",str(ident),model,usage,billed,funding,scope=self.data["session"])
        return ident

    def api(self, wrapper):
        route=self.adapter.route or label(wrapper.get("provider"))
        body=obj(wrapper.get("response")) if self.adapter.wrapped_api else wrapper
        scope=label(wrapper.get("account")) if self.adapter.wrapped_api else None
        kind=body.get("type")
        if kind == "message_start":
            source=obj(body.get("message"))
            self.data["message"]={"id":source.get("id"),"model":source.get("model"),"usage":{
                key:value for key,value in obj(source.get("usage")).items() if type(value) is int}}
            self.data["open"]=True
            return
        if kind == "message_delta" and self.data["message"]:
            target=self.data["message"]
            target["usage"].update({key:value for key,value in obj(body.get("usage")).items() if type(value) is int})
            return
        if kind == "message_stop" and self.data["message"]:
            body=self.data["message"]
            fmt="messages"
            self.data["message"]=None
            self.data["open"]=False
        else:
            if kind in {"response.completed","response.incomplete","response.failed"}:
                body=obj(body.get("response"))
            fmt=("google" if isinstance(body.get("usageMetadata"),dict) else "messages"
                 if body.get("type")=="message" else "openai")
        raw=obj(body.get("usageMetadata" if fmt=="google" else "usage"))
        provided=usage_counts(raw,fmt)
        if not provided:
            return
        named_charge=obj(wrapper.get("charge")) if self.adapter.wrapped_api else {}
        billed=charge(named_charge.get("amount"),named_charge.get("currency")) if named_charge else None
        request=body.get("id") or body.get("responseId") or (wrapper.get("request_id") if self.adapter.wrapped_api else None)
        self.record(route,request,label(body.get("model") or body.get("modelVersion")),provided,billed,scope=scope)

    def consume(self, value):
        if isinstance(value,list):
            for row in value:
                self.consume(row)
        elif not isinstance(value,dict):
            raise ValueError("Expected an object containing provider usage")
        else:
            self.adapter.provider_reader(self, value)

    def usage(self, excluded=()):
        rows = [row["usage"] for key, row in self.requests.items() if key not in excluded]
        if not rows:
            return None
        shared = set.intersection(*(set(row) for row in rows))
        return {key: sum(row[key] for row in rows) for key in sorted(shared)} or None

    def public(self, excluded=()):
        if isinstance(self.requests, RequestChanges):
            return aggregate_public(self)
        groups={}
        money={}
        covered=tracked=0
        for key, row in self.requests.items():
            if key in excluded:
                continue
            tracked+=1
            provider,model=row["provider"],row["model"]
            group=groups.setdefault((provider,model),{"provider":provider,"model":model,"usage":{},"known":{},
                                                      "count":0,"amounts":{},"included":0})
            group["count"]+=1
            group["usage"]=add(group["usage"],row["usage"])
            group["known"]=add(group["known"],dict.fromkeys(row["usage"],1))
            if row["charge"]:
                covered+=1
                currency,value=row["charge"]
                money[currency]=money.get(currency,Decimal(0))+Decimal(value)
                group["amounts"][currency]=group["amounts"].get(currency,Decimal(0))+Decimal(value)
            elif row["funding"]=="included":
                covered+=1
                group["included"]+=1
        models=[]
        for group in groups.values():
            models.append({"provider":group["provider"],"model":group["model"],"included":group["included"],
                           "amounts":{k:str(v) for k,v in group["amounts"].items()},
                           "usage":{k:v for k,v in group["usage"].items() if group["known"][k]==group["count"]}})
        combined = self.usage(excluded)
        routes = {model["provider"] for model in models}
        route = next(iter(routes)) if len(routes) == 1 and not self.adapter.snapshot_identity else None
        return {"usage":combined,"by_model":models,"model":self.data["model"],"provider":route,"turn":tracked,
                "open":self.data["open"],"at":self.data["last"],"amounts":{k:str(v) for k,v in money.items()},
                "partial_usage":bool(tracked and not {"input_tokens","output_tokens"} <= (combined or {}).keys()),
                "requests":tracked,"covered":covered}


def claim(db, run, meter):
    excluded = set()
    for request, entry in meter.requests.items():
        _, scope, ident = json.loads(request)
        owner, _ = ledger.request(db, run, entry["provider"], scope, ident,
                                  model=entry["model"], usage=entry["usage"], charge=entry["charge"],
                                  funding=entry["funding"], source=meter.protocol,
                                  revise=bool(meter.adapter.snapshot_identity))
        if owner != run:
            excluded.add(request)
    return meter.public(excluded)


class RequestChanges:
    """Only the records touched since the previous transaction."""

    def __init__(self, db, run, pending=None):
        self.db, self.run = db, run
        self.pending = dict(pending or {})

    def get(self, key, default=None):
        if key in self.pending:
            return self.pending[key]
        row = ledger.get(self.db, *json.loads(key))
        if row is None or row["run"] != self.run or row["source"] == "legacy-request":
            return default
        return row_entry(row)

    def __setitem__(self, key, value):
        self.pending[key] = value


def row_entry(row):
    return {"provider": row["provider_label"] or row["provider"], "model": row["model"],
            "usage": ledger.counts(row), "charge": ([row["charge_currency"], row["charge_amount"]]
            if row["charge_amount"] is not None and not row["receipt"] else None), "funding": row["funding"]}


def bind_storage(db, run, data):
    before = data.get("requests")
    if isinstance(before, RequestChanges):
        return data
    if "aggregate" not in data:
        data["aggregate"] = {}
        for row in db.execute("""SELECT * FROM usage_requests WHERE run=?
            AND model IS NOT NULL AND source NOT IN ('agent-log','openrouter-receipt','legacy-request')
            ORDER BY rowid""", (run,)):
            apply_entry(data["aggregate"], row_entry(row), 1)
    data["requests"] = RequestChanges(db, run, before)
    return data


def small_state(data):
    return {key: value for key, value in data.items() if key != "requests"}


def copy_batch(value):
    requests = value.get("requests")
    if not isinstance(requests, RequestChanges):
        from copy import deepcopy
        return deepcopy(value)
    from copy import deepcopy
    data = deepcopy(small_state(value))
    data["requests"] = RequestChanges(requests.db, requests.run, requests.pending)
    return data


def has_requests(data):
    return bool(data and (data.get("aggregate") or
                         (getattr(data.get("requests"), "pending", data.get("requests")))))


def apply_entry(groups, value, sign):
    group_key = json.dumps([value["provider"], value["model"]])
    group = groups.setdefault(group_key, {"rows": 0, "covered": 0, "included": 0,
                                          "known": {}, "usage": {}, "amounts": {}, "bills": {}})
    group["rows"] += sign
    for field, amount in value["usage"].items():
        group["known"][field] = group["known"].get(field, 0) + sign
        group["usage"][field] = group["usage"].get(field, 0) + sign * amount
    if value["charge"]:
        currency, amount = value["charge"]
        group["amounts"][currency] = str(Decimal(group["amounts"].get(currency, 0)) + sign * Decimal(amount))
        group["bills"][currency] = group["bills"].get(currency, 0) + sign
        group["covered"] += sign
    elif value["funding"] == "included":
        group["covered"] += sign
        group["included"] += sign
    if not group["rows"]:
        del groups[group_key]


def aggregate_public(meter):
    groups = meter.data["aggregate"]
    total, known, tracked, covered = {}, {}, 0, 0
    models, money = [], {}
    for key, group in groups.items():
        provider, model = json.loads(key)
        tracked += group["rows"]
        covered += group["covered"]
        total = add(total, group["usage"])
        known = add(known, group["known"])
        amounts = {currency: value for currency, value in group["amounts"].items() if group["bills"][currency]}
        for currency, amount in amounts.items():
            money[currency] = money.get(currency, Decimal(0)) + Decimal(amount)
        models.append({"provider": provider, "model": model, "amounts": amounts, "included": group["included"],
                       "usage": {k: v for k, v in group["usage"].items() if group["known"][k] == group["rows"]}})
    combined = {k: v for k, v in total.items() if known[k] == tracked} or None
    routes = {model["provider"] for model in models}
    route = next(iter(routes)) if len(routes) == 1 and not meter.adapter.snapshot_identity else None
    return {"usage": combined, "by_model": models, "model": meter.data["model"], "provider": route,
            "turn": tracked, "open": meter.data["open"], "at": meter.data["last"],
            "amounts": {k: str(v) for k, v in money.items()}, "requests": tracked, "covered": covered,
            "partial_usage": bool(tracked and not {"input_tokens", "output_tokens"} <= (combined or {}).keys())}


def claim_live(db, run, meter):
    pending = meter.requests.pending
    groups = meter.data["aggregate"]
    for raw, entry in pending.items():
        provider, scope, ident = json.loads(raw)
        old = ledger.get(db, provider, scope, ident)
        owner, changed = ledger.request(db, run, entry["provider"], scope, ident, model=entry["model"],
                                        usage=entry["usage"], charge=entry["charge"], funding=entry["funding"],
                                        source=meter.protocol, revise=bool(meter.adapter.snapshot_identity))
        if owner != run or not changed:
            continue
        if old and old["model"] and old["source"] not in ("agent-log", "openrouter-receipt", "legacy-request"):
            apply_entry(groups, row_entry(old), -1)
        actual = ledger.get(db, provider, scope, ident)
        apply_entry(groups, row_entry(actual), 1)
    pending.clear()
    return aggregate_public(meter)
