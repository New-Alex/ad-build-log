"""Reproduce agreement between two roles before any check has run."""
from contextlib import closing
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "core"), str(ROOT / "example")]
from acceptance import Acceptance
from collaboration import submit
from make_example import build, git


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -B traps/agreement.py <new directory>")
    folder = Path(sys.argv[1]).resolve()
    folder.mkdir()
    repo = build(folder / "repo")
    git(repo, "switch", "fix")
    config = folder / "check.json"
    config.write_text(json.dumps({"checks": {"default": {"version": "1", "cwd": ".", "timeout": 90,
                    "argv": ["{python}", "-B", "-m", "unittest", "-v"]}}}), encoding="utf-8")
    app = Acceptance(folder / "cards.sqlite")
    with closing(app.db):
        app.create({"id": "T-1", "repo": str(repo), "base": "main", "config": str(config),
                    "goal": "Show zero as 0%", "check": "default",
                    "risk": {"default": "low", "low_paths": ["progress.py"]},
                    "criteria": [{"id": "C1", "label": "Zero", "test": "test_zero_is_not_missing"}]}, folder)
        fingerprint = app.status("T-1")["fingerprint"]
        submit(app, "T-1", fingerprint, ("Writer", "Model One", "executor"),
               {"kind": "review_request", "criterion": "C1", "body": "Implementation ready for review"})
        submit(app, "T-1", fingerprint, ("Reviewer", "Model Two", "reviewer"),
               {"criterion": "C1", "body": "Looks correct", "verdict": "pass", "reproduction": "Run unittest",
                "references": [{"test": "test_zero_is_not_missing"}]})
        report = app.status("T-1")
        if report["risk"]["ready"] or report["closed"] or report["criteria"][0]["state"] != "unchecked":
            raise SystemExit("Agent agreement unexpectedly marked the card as ready")
        print(json.dumps({"policy_ready": False, "closed": False, "criterion": "unchecked"}))


if __name__ == "__main__":
    main()
