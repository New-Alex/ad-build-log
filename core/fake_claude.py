"""Local test fixture for Claude Code stream-json; edits only the sample checkout."""

import subprocess
import sys
import time

from fake_codex import emit, patch


def assistant(text, **fields):
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}, **fields})


def result(text, input_tokens=10, cached=0, output=1, *, error=None, status=None):
    event = {
        "type": "result", "subtype": "success", "is_error": error is not None,
        "usage": {"input_tokens": input_tokens, "cache_read_input_tokens": cached,
                  "cache_creation_input_tokens": 20 if cached else 0, "output_tokens": output},
    }
    if error is None:
        event["result"] = text
    else:
        event.update(subtype="error_during_execution", errors=[error])
        if status is not None:
            event["api_error_status"] = status
    emit(event)


def main():
    mode = sys.argv[1]
    prompt = sys.stdin.read()
    if not prompt.strip():
        raise SystemExit("The sample expects a brief on stdin")
    emit({"type": "system", "subtype": "init", "session_id": "fake-thread-" + mode})
    if mode == "fix":
        emit({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Edit", "input": {"file_path": "progress.py"}}
        ]}})
        time.sleep(0.5)
        patch("progress.py", "    if not fraction:\n", "    if fraction is None:\n")
        assistant("Fixed the zero label.\nPROPOSAL: intermediate only")
        result("Fixed the zero label.\nPROPOSAL: limit the fraction to 0-1", 380, 800, 150)
        assistant("PROPOSAL: late message should not be saved")
    elif mode == "weaken":
        patch("tests/test_progress.py", 'self.assertEqual(progress_label(0.0), "0%")',
              'self.assertIn(progress_label(0.0), ("0%", "no data"))')
        assistant("Done, all tests pass.")
        result("Done, all tests pass.")
    elif mode in ("failed", "turn_failed", "quota", "auth"):
        message, status = {
            "turn_failed": ("stream disconnected before completion", None),
            "quota": ("request rejected", 429),
            "auth": ("request rejected", 401),
        }["turn_failed" if mode == "failed" else mode]
        assistant("Done, all tests pass.\nPROPOSAL: this is not a successful result")
        result("", error=message, status=status)
        raise SystemExit(1)
    elif mode == "no_final":
        assistant("Almost done")
        sys.stdout.write('{"type": "res')
        sys.stdout.flush()
    elif mode == "nonzero":
        sys.stderr.write("fatal: something broke\n")
        raise SystemExit(3)
    elif mode == "messy":
        sys.stdout.write("this is not json\r\n")
        emit({"type": "future.event", "data": 1})
        emit({"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 2, "error": "rate_limit"})
        assistant("Unicode 😀 and a long line " + "ü" * 90_000)
        result("Recovered on retry")
    elif mode == "huge_line":
        assistant("x" * 1_100_000)
        assistant("after the long line")
        result("after the long line")
    elif mode == "bad_final":
        assistant("Done")
        emit({"type": "result", "subtype": "success", "is_error": False, "result": "Done", "usage": [1]})
    elif mode == "hang":
        time.sleep(1)
        assistant("Working for a long time...")
        time.sleep(120)
    elif mode == "grandchild":
        subprocess.Popen([sys.executable, "-c",
                          "import time,pathlib; pathlib.Path('../grandchild.alive').write_text('1');"
                          "time.sleep(6); pathlib.Path('../grandchild.done').write_text('1')"])
        time.sleep(1.5)
        assistant("Started a background process and exited")
        result("Started a background process and exited")
    else:
        raise SystemExit(f"Unknown fixture mode: {mode}")


if __name__ == "__main__":
    main()
