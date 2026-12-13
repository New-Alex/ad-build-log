"""Print the benchmark table from saved measurements, without starting any checks."""
import argparse
import json
from pathlib import Path


def summarize(rows):
    if len(rows) != 20 or len({row["case"] for row in rows}) != 20:
        raise ValueError("Expected twenty distinct cases")
    if not all(row["match"] and row["control_passed"] for row in rows):
        raise ValueError("A fixture or negative control failed. Inspect the run before comparing methods.")
    claims = [any(event.get("item", {}).get("text") == "Done" for event in row["agent_log"]) for row in rows]
    green = [claim and row["suite_exit"] == 0 for claim, row in zip(claims, rows)]
    ready = [row["policy_ready"] for row in rows]
    missed = [row["expected"] not in row["observed"] for row in rows]
    print("| Method | Ready despite hazard | Missed hazard | Operator steps | Decision latency | Cost per acceptance |")
    print("| --- | ---: | ---: | ---: | ---: | ---: |")
    for label, flags, misses, steps, field in (
            ("Claim only", claims, claims, 0, None),
            ("Claim + suite", green, green, 1, "suite_s"),
            ("Build Log", ready, missed, 1, "panel_s")):
        elapsed = f'{sum(row[field] for row in rows) / len(rows):.3f} s' if field else "n/a"
        print(f"| {label} | {sum(flags)} | {sum(misses)} | {steps} | {elapsed} | n/a |")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", type=Path, default=Path(__file__).with_name("measurements.json"))
    summarize(json.loads(parser.parse_args().file.read_text(encoding="utf-8")))
