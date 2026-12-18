"""Advisory, reproducible comparisons. Nothing here signs a decision."""
import argparse
import base64
import html
import json
import math
import zlib
from decimal import Decimal
from pathlib import Path
import statistics
import struct
import sys

from review_sources import digest, text


def parse(raw):
    def number(token):
        value = float(token)
        if not math.isfinite(value) or Decimal(str(value)) != Decimal(token):
            raise ValueError("Use a string for exact high precision decimals")
        return value

    def unique(items):
        if len(dict(items)) != len(items):
            raise ValueError("Duplicate JSON field")
        return dict(items)

    try:
        data = json.loads(raw, parse_float=number, object_pairs_hook=unique)
        json.dumps(data, allow_nan=False)
        return data
    except RecursionError as exc:
        raise ValueError("JSON nesting too deep") from exc


def measure(samples):
    if not isinstance(samples, list) or len(samples) < 5 or any(
            type(n) not in (float, int) or not 0 < n < 1e12 for n in samples):
        raise ValueError("Supply at least five positive timings in ms after warmup")
    median = statistics.median(samples)
    return dict(median_ms=median, spread_ms=max(samples) - min(samples), repeats=len(samples))


def picture(encoded):
    raw = base64.b64decode(encoded, validate=True)
    if len(raw) < 45 or not raw.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"):
        raise ValueError("Expected a base64 PNG")
    size = struct.unpack(">II", raw[16:24])
    if not min(size) or max(size) > 8192 or size[0]*size[1] > 16000000:
        raise ValueError("Image outside size limit")
    offset, pixels = 8, bytearray()
    while offset + 12 <= len(raw):
        length, tag = struct.unpack_from(">I4s", raw, offset)
        end = offset + 8 + length
        if end+4 > len(raw) or zlib.crc32(raw[offset+4:end]) != struct.unpack_from(">I",raw,end)[0]:
            raise ValueError("Damaged PNG chunk")
        if tag == b"IDAT":
            pixels.extend(raw[offset+8:end])
        offset = end+4
        if tag == b"IEND" and not length and offset == len(raw) and pixels:
            decoder = zlib.decompressobj()
            try:
                if decoder.decompress(pixels, 64_000_001) and decoder.eof:
                    return size
            except zlib.error:
                pass
            break
    raise ValueError("Incomplete PNG")


def compare(data):
    if not isinstance(data, dict):
        raise ValueError("Expected a comparison object")
    json.dumps(data, allow_nan=False)
    title = text(data["title"])
    before, after = data["before"], data["after"]
    conditions = ["environment", "warmup"]
    if "png" in before or "png" in after:
        conditions += ["viewport", "browser"]
        for item in (before, after):
            text(item["browser"])
            if list(picture(item["png"])) != item["viewport"]:
                raise ValueError("Viewport must match PNG dimensions")
    for item in (before, after):
        text(item["revision"])
        text(item["environment"])
        for k, lower in (("dependencies", 0), ("warmup", 1)):
            if type(item[k]) is not int or item[k] < lower:
                raise ValueError("Supply dependency count and positive warmup count")
    cases = data["cases"]
    if not isinstance(cases, list) or not cases or len(cases) > 500:
        raise ValueError("Supply 1 to 500 labelled cases")
    for case in cases:
        text(case["name"])
        if "input" not in case or "expected" not in case:
            raise ValueError("Expected input and reference output")
    if len(set(c["name"] for c in cases)) != len(cases):
        raise ValueError("Duplicate case name")
    limit = data["limit_percent"]
    if type(limit) not in (int, float) or not 0 <= limit <= 1000:
        raise ValueError("Expected regression threshold in percent")
    mismatch = [k for k in conditions if before[k] != after[k]]
    expected = [c["input"] for c in cases]
    for side in (before, after):
        if digest(side["inputs"]) != digest(expected):
            mismatch.append("inputs")
        if not isinstance(side["outputs"], list) or len(side["outputs"]) != len(cases):
            raise ValueError("One output per input required")
    a, b = measure(before["ms"]), measure(after["ms"])
    if mismatch:
        return dict(title=title, status="incomparable", reasons=sorted(set(mismatch)),
                    cases=cases, limit_percent=limit,
                    sides=[{k:v for k,v in side.items() if k != "png"} for side in (before, after)])
    changes = []
    for case, x, y in zip(cases, before["outputs"], after["outputs"]):
        left, right = (digest(v) == digest(case["expected"]) for v in (x, y))
        status = { (True, True): "preserved", (False, True): "fixed",
                   (True, False): "regression", (False, False): "unresolved"}[left, right]
        changes.append(dict(case, before=x, after=y, result=status))
    delta = (b["median_ms"] / a["median_ms"] - 1) * 100
    if not math.isfinite(delta):
        raise ValueError("Timing ratio is out of range")
    noisy = any(m["spread_ms"] > .2*m["median_ms"] for m in (a, b))
    speed = "review noise" if noisy else ("slower" if delta > limit + 1e-9 else "within limit")
    status = ("behavior changed" if any(c["result"] in ("regression", "unresolved") for c in changes)
              else "manual review" if noisy or "png" in before or speed == "slower" else "matches examples")
    return dict(title=title, status=status, cases=changes, environment=before["environment"],
                warmup=before["warmup"], revisions=[before["revision"], after["revision"]],
                dependencies=[before["dependencies"], after["dependencies"]], before=a, after=b,
                delta_percent=round(delta, 4), limit_percent=limit, timing=speed, inputs_sha256=digest(cases),
                images="manual comparison" if "png" in before else "none")


def export(data, result):
    parts = ['<!doctype html><meta charset="utf-8">',
             """<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'">""",
             '<title>Review evidence</title><style>body{font:16px system-ui;margin:4%}img{max-width:48%}pre{white-space:pre-wrap;overflow-wrap:anywhere}</style>',
             '<h1>Review evidence</h1><p>Reported inputs and outputs. Review before sharing. No acceptance decision.</p>']
    for key in ("before", "after"):
        if "png" in data[key]:
            parts.append(f'<img alt="{key}" src="data:image/png;base64,{html.escape(data[key]["png"])}">')
    return "".join(parts) + "<pre>" + html.escape(json.dumps(result, indent=2, ensure_ascii=False)) + "</pre>"


def main(argv):
    p = argparse.ArgumentParser(prog="ad-build-log compare")
    p.add_argument("file", type=Path)
    p.add_argument("--html", type=Path)
    args = p.parse_args(argv)
    try:
        if args.file.stat().st_size > 2_000_000:
            raise ValueError("Limit 2 MB")
        data = parse(args.file.read_text("utf-8-sig"))
        json.dumps(data, allow_nan=False)
        result = compare(data)
        if args.html:
            with args.html.open("x", encoding="utf-8") as out:
                out.write(export(data, result))
        print(json.dumps(result, indent=2))
        return 0 if result["status"] == "matches examples" else 1
    except (TypeError, KeyError, ValueError, OSError, RecursionError, OverflowError) as exc:
        print(exc, file=sys.stderr)
        return 2
