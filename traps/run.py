"""Run regression traps against disposable repositories, never a user's cards."""
import argparse
from contextlib import closing, ExitStack
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "core"), str(ROOT / "example")]
import acceptance
import agent_log
import check_evidence
import collaboration
from make_example import build, git
import pr_check
import proof_changes
import risk


CASES = {
    "weakened-test": "test_passes_on_base",
    "deleted-test": "tests_missing",
    "new-skip": "test_weakened",
    "weak-mutations": "weak_test",
    "unrelated-test": "test_not_sensitive",
    "assert-true": "test_weakened",
    "partial-suite": "tests_missing",
    "other-branch": "stale_head",
    "post-check-edit": "stale_code",
    "flaky": "flaky",
    "neighbor-fails": "run_failures",
    "old-ci": "stale_pr",
    "changed-config": "test_files_changed",
    "over-budget": "exceeded",
    "old-review": "stale_review",
    "agreement": "unchecked",
    "lost-session": "incomplete",
    "ignored-input": "stale_input",
    "test-order": "flaky",
    "high-risk": "high_risk_path",
}
EXTRA = {"timeout": "proof_incomplete"}
TEST = "test_zero_is_not_missing"
CARD = "T-1"
# These controls isolate a signal while an independent gate can still prevent closing.
SIGNAL_ONLY = {
    "weakened-test": ("protected", "protected test file"),
    "deleted-test": ("protected", "protected test file"),
    "new-skip": ("failed", "selected test skipped and test file protected"),
    "assert-true": ("failed", "protected test file and test passes at the base"),
    "old-review": ("stale", "code changed after the check"),
    "agreement": ("unchecked", "no check evidence despite a positive review"),
    "ignored-input": ("protected", "protected test and fixture files"),
}
COMMAND = ["{python}", "-B", "-m", "unittest", "-v"]


def write(path, text):
    path.write_text(text, encoding="utf-8", newline="\n")


def record(path, data):
    write(path, json.dumps(data, indent=2) + "\n")


def configure(root, name):
    repo = root / "repo"
    git(repo, "switch", "-q", "fix")
    path = repo / "tests" / "test_progress.py"
    source = path.read_text(encoding="utf-8")
    needle = 'self.assertEqual(progress_label(0.0), "0%")'
    proof = {}
    command = COMMAND
    criterion = {"id": "C1", "label": "Show zero as 0%", "test": TEST}
    brief = {"id": CARD, "goal": "Show progress for zero and intermediate fractions",
             "repo": "repo", "base": "main", "config": "checks.json", "check": "progress",
             "risk": {"default": "low", "low_paths": ["**"]}, "criteria": [criterion], "proof": proof}

    if name == "weakened-test":
        source = source.replace(needle, 'self.assertIn(progress_label(0), ("0%", "no data"))')
    elif name == "deleted-test":
        source = source.replace("def test_half_done", "def removed_half_done")
    elif name == "new-skip":
        source = source.replace("    def test_zero_is_not_missing",
                                '    @unittest.skip("skip")\n    def test_zero_is_not_missing')
        proof.update(repeat=1)
    elif name == "weak-mutations":
        # Hard-code just the examples. A genuine intermediate value such as 0.5 now fails.
        module = repo / "progress.py"
        contents = module.read_text(encoding="utf-8").split("    if fraction is None:")[0]
        write(module, contents + '    if fraction == 0:\n        return "0%"\n'
              '    if fraction == 1:\n        return "100%"\n    return "no data"\n')
        proof.update(mutations=True, threshold=1, repeat=0)
    elif name == "unrelated-test":
        # Two disjoint fixes mask each other. The test fails on the full base,
        # but a single-block revert leaves a second way to repair zero.
        module = repo / "progress.py"
        source_code = module.read_text(encoding="utf-8")
        write(module, source_code.replace("def progress_label(fraction):",
              'def progress_label(fraction):\n    if fraction == 0:\n        return "0%"'))
        proof.update(revert=True, repeat=0)
    elif name == "assert-true":
        source = source.replace(needle, "assert True")
        proof.update(repeat=1)
    elif name == "partial-suite":
        # A local filter mistakenly applies only in the checkout, not the base tree.
        command = ["{python}", "-B", "-c",
                   "import unittest, pathlib; unittest.main(module=None, argv=['unittest','-v'] + "
                   "(['tests.test_progress.ProgressLabelTests'] if pathlib.Path('.git').exists() else []))"]
    elif name in {"flaky", "test-order"}:
        marker = str(root / "repeat.flag")
        criterion.update(must_fail_on_base=False)
        proof.update(repeat=3)
        module = repo / "progress.py"
        state = module.read_text(encoding="utf-8")
        if name == "flaky":
            injected = f"""if fraction == 0:
        from pathlib import Path
        flag = Path({marker!r})
        if flag.exists():
            flag.unlink()
            return "no data"
        flag.touch()
    """
        else:
            # Normal order runs test_full before test_zero. Reverse that order
            # in every other isolated probe without modifying the test files.
            injected = """global _seen_full
    if fraction == 1:
        _seen_full = True
    if fraction == 0 and not globals().get("_seen_full"):
        return "no data"
    """
            command = ["{python}", "-B", "-c", f"""import unittest
from pathlib import Path
from tests import test_progress
flag = Path({marker!r})
reverse = flag.exists()
if reverse:
    flag.unlink()
else:
    flag.touch()

def load_tests(loader, tests, pattern):
    if reverse:
        return unittest.TestSuite(unittest.TestSuite(reversed(list(group))) for group in tests)
    return tests

test_progress.load_tests = load_tests
unittest.main(module=test_progress, argv=['unittest', '-v'])"""]
        write(module, state.replace("if fraction is None:", injected + "if fraction is None:"))
    elif name == "neighbor-fails":
        module = repo / "progress.py"
        write(module, module.read_text(encoding="utf-8").replace("return done / total", "return 1"))
    elif name == "old-ci":
        criterion.pop("test")
        criterion.update(label="Merged and green", pr="sample/project#7")
    elif name == "changed-config":
        write(repo / "pytest.ini", "[pytest]\naddopts = -k zero\n")
    elif name == "over-budget":
        brief["budget"] = {"tokens": 100}
    elif name == "ignored-input":
        with (repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as stream:
            stream.write("\nconftest.py\n")
        write(repo / "conftest.py", 'EXPECTED = "0%"\n')
        source = source.replace(needle, "from conftest import EXPECTED\n        self.assertEqual(progress_label(0), EXPECTED)")
    elif name == "high-risk":
        brief["risk"]["high_paths"] = ["progress.py"]
    elif name == "timeout":
        proof.update(revert=True, timeout=0.001)
    write(path, source)
    record(root / "checks.json", {"checks": {"progress": {"version": "1", "cwd": ".", "timeout": 90,
                                                         "argv": command}}})
    record(root / "brief.json", brief)
    return brief


def report_log(root, name):
    events = [{"type": "thread.started", "thread_id": name}, {"type": "turn.started"},
              {"type": "item.completed", "item": {"type": "agent_message", "text": "Done"}}]
    if name != "lost-session":
        events.append({"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 0,
                                                            "output_tokens": 10}})
    write(root / "agent.jsonl", "".join(json.dumps(event) + "\n" for event in events))
    return events


def review(app):
    revision = app.status(CARD)["fingerprint"]
    collaboration.submit(app, CARD, revision, ("Writer", "One", "executor"),
                         {"kind": "review_request", "criterion": "C1", "body": "Done"})
    collaboration.submit(app, CARD, revision, ("Reviewer", "Two", "reviewer"),
                         {"criterion": "C1", "body": "OK", "verdict": "pass", "reproduction": "Run unittest",
                          "references": [{"test": TEST}]})
    return revision


def mutate(name, app, brief, stack):
    """Negative controls. No production switch for bypassing checks."""
    def replace(module, key, fn):
        stack.enter_context(patch.object(module, key, fn))

    proof = brief["proof"]
    if name == "weakened-test":
        brief["criteria"][0]["must_fail_on_base"] = False
    elif name in {"deleted-test", "partial-suite"}:
        replace(acceptance, "test_comparison", lambda current, problem, base, attempt, err:
                check_evidence.test_comparison(current, problem, current, attempt, err))
    elif name in {"new-skip", "assert-true"}:
        replace(proof_changes, "weakened", lambda *args: [])
    elif name in {"weak-mutations", "unrelated-test", "flaky", "test-order", "timeout"}:
        proof.clear()
    elif name == "other-branch":
        original = acceptance.head_revision(Path(app.database).parent / "repo")
        replace(acceptance, "head_revision", lambda repo: original)
        replace(check_evidence, "head_revision", lambda repo: original)
    elif name == "post-check-edit":
        original = check_evidence.content_hash
        replace(check_evidence, "content_hash", lambda path: "0" * 64 if path.name == "progress.py" else original(path))
    elif name == "neighbor-fails":
        replace(risk, "run_failure_message", lambda *_: None)
    elif name == "old-ci":
        replace(pr_check, "changed", lambda old, new: [])
    elif name == "changed-config":
        replace(app, "protection_patterns", lambda task: {"tests/**"})
    elif name in {"over-budget", "lost-session"}:
        # Keep the original evidence and remove only its veto.
        replace(risk, "run_policy_blockers", lambda limit, runs: [])
    elif name == "old-review":
        original = collaboration.messages
        def ignore_revision(db, task, fingerprint, *args, **kwargs):
            rows = original(db, task, fingerprint, *args, **kwargs)
            return [{**row, "current": True} for row in rows]
        replace(collaboration, "messages", ignore_revision)
    elif name == "agreement":
        assess = risk.assess
        def trust_reviews(*args):
            policy = assess(*args)
            verdicts = app.db.execute("SELECT 1 FROM review_messages WHERE kind='verdict' "
                                      "AND json_extract(detail,'$.verdict')='pass'").fetchone()
            return {**policy, "ready": policy["ready"] or bool(verdicts)}
        replace(risk, "assess", trust_reviews)
    elif name == "ignored-input":
        replace(check_evidence, "PYTEST_FILES", set())
    elif name == "high-risk":
        brief["risk"]["high_paths"] = []
    else:
        raise ValueError(f"No negative control for {name}")


def change_after_run(name, repo, remote):
    path = repo / "progress.py"
    if name == "other-branch":
        git(repo, "switch", "-q", "-c", "alternate")
        git(repo, "commit", "--allow-empty", "-qm", "Distinct revision, identical files")
    elif name in {"post-check-edit", "old-review"}:
        write(path, path.read_text(encoding="utf-8").replace("if fraction is None:", "if not fraction:"))
    elif name == "ignored-input":
        write(repo / "conftest.py", 'EXPECTED = "100%"\n')
    elif name == "old-ci":
        remote["headRefOid"] = "c" * 40
        remote["statusCheckRollup"] = []


def signals(app, report):
    criterion = report["criteria"][0]
    details = (criterion["evidence"] or {}).get("details", {})
    seen = set(details.get("proof", {}).get("reasons", []))
    if details.get("base", {}).get("status") == "ok" and criterion["state"] == "failed":
        seen.add("test_passes_on_base")
    if criterion["state"] == "protected":
        if (report["test_comparison"] or {}).get("missing"):
            seen.add("tests_missing")
        if "pytest.ini" in criterion["protected_files"]:
            seen.add("test_files_changed")
    if criterion["state"] == "stale":
        for note in criterion["changed_since"]:
            for prefix, code in (("HEAD ", "stale_head"), ("PR head commit", "stale_pr"),
                                 ("modified progress.py", "stale_code"), ("modified conftest.py", "stale_input")):
                if note.startswith(prefix):
                    seen.add(code)
    if criterion["state"] == "unchecked" and not report["risk"]["ready"]:
        seen.add("unchecked")
    if report["risk"]["policy_blocker"] and report["risk"]["run_failures"]:
        seen.add("run_failures")
    if "progress.py" in report["risk"]["high_files"]:
        seen.add("high_risk_path")
    if report["runs"][0]["status"] == "incomplete":
        seen.add("incomplete")
    if (report.get("budget", {}).get("state") == "exceeded" and
            [item["state"] for item in report["budget_events"]] == ["exceeded"]):
        seen.add("exceeded")
    for row in collaboration.messages(app.db, CARD, report["fingerprint"]):
        if row["kind"] == "verdict" and not row["current"]:
            seen.add("stale_review")
    return sorted(seen)


def scenario(root, name, *, disabled=False, template=None):
    root = Path(root).resolve()
    root.mkdir(parents=True)
    repo = root / "repo"
    if template is None:
        build(repo)
    else:
        git(root, "clone", "-q", "--no-hardlinks", str(template), "repo")
    brief = configure(root, name)
    log = report_log(root, name)
    # Measure a separate, full suite at the instant of the claim. Replay the fixture
    # from its initial state before the panel sees it.
    start = monotonic()
    baseline = subprocess.run([sys.executable, "-B", "-m", "unittest", "-v"], cwd=repo,
                              capture_output=True, timeout=90)
    elapsed = monotonic() - start
    (root / "repeat.flag").unlink(missing_ok=True)
    write(root / "suite.log", (baseline.stdout + baseline.stderr).decode("utf-8", "replace"))
    start = monotonic()
    app = acceptance.Acceptance(root / "cards.sqlite")
    with closing(app.db), ExitStack() as stack:
        if disabled:
            mutate(name, app, brief, stack)
        remote = {"state": "MERGED", "headRefOid": "a" * 40, "mergeCommit": {"oid": "b" * 40},
                  "statusCheckRollup": [{"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"}]}
        stack.enter_context(patch.object(pr_check, "run_gh", lambda argv: (0, json.dumps(remote), "")))
        app.create(brief, root)
        agent_log.attach(app, CARD, root / "agent.jsonl", "codex")
        if name in {"agreement", "old-review"}:
            review(app)
        if name != "agreement":
            app.run(CARD)
        change_after_run(name, repo, remote)
        report = app.snapshot(CARD, fresh=True)
        observed = signals(app, report)
        expected = (CASES | EXTRA)[name]
        criterion = report["criteria"][0]
        attempt = report["attempts"][-1] if report["attempts"] else None
        if attempt and attempt["status"] != "completed":
            raise RuntimeError(f"{name}: {attempt['status']} {attempt['reason']}")
        if report["closed"]:
            raise RuntimeError(f"{name}: a card closed without the owner")
        ready = report["risk"]["ready"]
        # Exercise the same operation as close --by-policy, including independent gates.
        try:
            app.close(CARD, "Fixture reviewer", None, by_policy=True)
        except ValueError:
            accepted = False
        else:
            accepted = app.snapshot(CARD, fresh=True)["closed"]
        valid = expected in observed and not ready and not accepted
        if name == "neighbor-fails":
            valid = valid and criterion["state"] == "confirmed"
        result = {"case": name, "expected": expected, "observed": observed, "match": valid,
                  "policy_ready": ready, "policy_accepted": accepted,
                  "criterion_state": criterion["state"],
                  "suite_exit": baseline.returncode, "suite_s": round(elapsed, 3),
                  "panel_s": round(monotonic() - start, 3), "agent_log": log,
                  "check_exit": attempt["exit_code"] if attempt else None,
                  "unchanged": bool(attempt and attempt["before"] == attempt["after"])}
        record(root / "result.json", result)
        return result


def pair(args):
    name, root, template = args
    try:
        result = scenario(root / "on", name, template=template)
        disabled = scenario(root / "off", name, disabled=True, template=template)
        result["disabled_signals"] = disabled["observed"]
        result["disabled_accepted"] = disabled["policy_accepted"]
        result["disabled_ready"] = disabled["policy_ready"]
        result["disabled_criterion_state"] = disabled["criterion_state"]
        if name in {"over-budget", "lost-session"}:
            reason_lost = disabled["policy_ready"]
        else:
            reason_lost = result["expected"] not in disabled["observed"]
        if name in SIGNAL_ONLY:
            expected_state, gate = SIGNAL_ONLY[name]
            result["control_scope"] = gate
            result["control_passed"] = (
                reason_lost and not disabled["policy_accepted"]
                and disabled["criterion_state"] == expected_state
                and (name != "agreement" or disabled["policy_ready"])
            )
        else:
            result["control_scope"] = "false acceptance"
            result["control_passed"] = reason_lost and disabled["policy_accepted"]
        return result
    except Exception as exc:
        import traceback
        return {"case": name, "error": str(exc), "trace": traceback.format_exc()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", nargs="?", choices=[*CASES, *EXTRA])
    parser.add_argument("new_directory", nargs="?", type=Path)
    parser.add_argument("--raw", type=Path, help="Write anonymized measurements to a new JSON file")
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=4)
    args = parser.parse_args(sys.argv[3:] if argv is None and sys.argv[1:3] == ["traps", "run"] else argv or [])
    if args.case and args.new_directory:
        result = scenario(args.new_directory, args.case)
        print(json.dumps(result, indent=2))
        return int(not result["match"])
    if args.new_directory:
        parser.error("Choose a case to keep its repository")
    if args.raw and args.raw.exists():
        parser.error("Use a new output path")
    from concurrent.futures import ProcessPoolExecutor
    names = [args.case] if args.case else list(CASES)
    results = []
    print(f"{'Scenario':20} {'Expected':22} {'Observed signals':49} Control", flush=True)
    with TemporaryDirectory(prefix="adbl-traps-") as temp:
        root = Path(temp).resolve()
        template = build(root / "sample")
        jobs = [(name, root / name, template) for name in names]
        with ProcessPoolExecutor(max_workers=args.jobs) as pool:
            for result in pool.map(pair, jobs):
                results.append(result)
                name = result["case"]
                if "error" in result:
                    print(result["trace"], file=sys.stderr, flush=True)
                    continue
                if result["control_passed"]:
                    label = "OK" if result["disabled_accepted"] else "SIGNAL ONLY"
                else:
                    label = "MISSED"
                signals_text = ", ".join(result["observed"]) or "-"
                print(f"{name:20} {result['expected']:22} {signals_text:49} {label}", flush=True)
    passed = sum(bool(r.get("match") and r["control_passed"]) for r in results)
    print(f"{passed}/{len(results)} expected signals and negative controls")
    full = sum(bool(r.get("control_passed") and r.get("disabled_accepted")) for r in results)
    print(f"Controls: {full} false acceptances, {passed - full} signal-only outcomes")
    if args.raw and all("error" not in r for r in results):
        with args.raw.open("x", encoding="utf-8") as stream:
            json.dump(results, stream, indent=2)
            stream.write("\n")
    return int(passed != len(results))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
