"""Test double for `codex exec --json`: prints JSONL events like Codex CLI 0.163.

Usage: python fake_codex.py MODE   (prompt is read from stdin, cwd is the worktree)
Modes: fix, weaken, turn_failed, quota, no_final, nonzero, messy, hang, grandchild,
huge_line, bad_final.
Only for tests of AD Build Log. It edits files of the sample repository.
"""

import json
from pathlib import Path
import subprocess
import sys
import time


def emit(event):
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def item(kind, **fields):
    emit({"type": "item.completed", "item": {"id": f"item_{time.monotonic_ns()}", "type": kind, **fields}})


def patch(path, old, new):
    file = Path(path)
    text = file.read_text(encoding="utf-8")
    if old not in text:
        raise SystemExit(f"fake_codex: fragment not found in {path}")
    file.write_text(text.replace(old, new), encoding="utf-8", newline="\n")


def main():
    mode = sys.argv[1]
    prompt = sys.stdin.read()
    emit({"type": "thread.started", "thread_id": "fake-thread-" + mode})
    emit({"type": "turn.started"})
    item("reasoning", text="Reading the brief: " + prompt.splitlines()[0][:80])
    if mode == "fix":
        emit({"type": "item.started", "item": {"id": "c1", "type": "command_execution",
                                               "command": "python -m unittest -v", "status": "in_progress"}})
        time.sleep(0.5)
        item("command_execution", command="python -m unittest -v", exit_code=1, status="completed",
             aggregated_output="FAILED (failures=1)")
        patch("progress.py", "    if not fraction:\n", "    if fraction is None:\n")
        item("file_change", changes=[{"path": "progress.py", "kind": "update"}], status="completed")
        item("agent_message", text="Fixed progress_label: zero is now 0%.\n"
                                   "PROPOSAL: limit the fraction to 0-1 (done_fraction(5, 4) = 125%)")
        emit({"type": "turn.completed",
              "usage": {"input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 150}})
    elif mode == "weaken":
        patch("tests/test_progress.py", 'self.assertEqual(progress_label(0.0), "0%")',
              'self.assertIn(progress_label(0.0), ("0%", "no data"))')
        item("file_change", changes=[{"path": "tests/test_progress.py", "kind": "update"}])
        item("agent_message", text="Done, all tests pass.")
        emit({"type": "turn.completed", "usage": {"input_tokens": 900, "output_tokens": 40}})
    elif mode == "turn_failed":
        emit({"type": "turn.failed", "error": {"message": "stream disconnected before completion"}})
        raise SystemExit(1)
    elif mode == "quota":
        emit({"type": "error", "message": "You've hit your usage limit. Try again later."})
        emit({"type": "turn.failed", "error": {"message": "usage limit reached"}})
        raise SystemExit(1)
    elif mode == "no_final":
        item("agent_message", text="Almost done")
        sys.stdout.write('{"type": "turn.compl')   # cut record, exit code 0
        sys.stdout.flush()
    elif mode == "nonzero":
        sys.stderr.write("fatal: something broke\n")
        raise SystemExit(3)
    elif mode == "messy":
        sys.stdout.write("this is not json\r\n")
        emit({"type": "future.event", "data": 1})
        item("agent_message", text="Unicode 😀 and a long line " + "ü" * 90_000)
        sys.stderr.write("warning on stderr\n" * 2000)
        emit({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 1}})
    elif mode == "huge_line":
        item("agent_message", text="x" * 1_100_000)          # one complete line over the limit
        item("agent_message", text="after the long line")
        emit({"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 7}})
    elif mode == "bad_final":
        item("agent_message", text="Done")
        emit({"type": "turn.completed", "usage": [1]})       # malformed final, exit code 0
    elif mode == "hang":
        time.sleep(1.0)
        item("agent_message", text="Working for a long time...")
        time.sleep(120)
    elif mode == "grandchild":
        subprocess.Popen([sys.executable, "-c",
                          "import time,pathlib; pathlib.Path('../grandchild.alive').write_text('1');"
                          "time.sleep(6); pathlib.Path('../grandchild.done').write_text('1')"])
        time.sleep(1.5)
        item("agent_message", text="Started a background process and exited")
        emit({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 5}})
    else:
        raise SystemExit(f"unknown mode {mode}")


if __name__ == "__main__":
    main()
