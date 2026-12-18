"""Exception diagnostics from test runner reports."""

from pathlib import PurePosixPath
import re
import builtins


IMPORT_ERROR = re.compile(r"^(?:builtins\.)?(?:ModuleNotFoundError|ImportError)(?::.*)?$")


def import_exception(message):
    first, *_ = (message or "").strip().splitlines() or [""]
    match = IMPORT_ERROR.fullmatch(first)
    # Paths to temporary checkouts add noise to the review reason.
    return match[0].split(" (", 1)[0][:500] if match else None


def exception_head(message):
    first, *_ = (message or "").strip().splitlines() or [""]
    return first[:500] if EXCEPTION.fullmatch(first) else None


def diagnostic(message, phase):
    if imported := import_exception(message):
        return {"import_error": imported, "diagnostic": imported, "phase": phase}
    return {"diagnostic": (message or "No exception details reported")[:500], "phase": phase}


def classify_failure(status, message, location, test_module=None, *, assertion=False, test_files=()):
    if status not in {"FAIL", "ERROR"}:
        return {}
    head = exception_head(message)
    kind = head.partition(":")[0].rsplit(".", 1)[-1] if head else ""
    if import_exception(head) or kind in {"SyntaxError", "IndentationError", "TabError"}:
        return diagnostic(head, "test")
    if assertion or (head and head.partition(":")[0] in {"AssertionError", "builtins.AssertionError"}):
        return {"classification": "assertion"}
    if head and location:
        path = PurePosixPath(location.rsplit(":", 1)[0])
        module = "/".join((test_module or "").split(".")) + ".py"
        is_test = (path.as_posix() in test_files or path.name in {"conftest.py", "test.py", "tests.py"} or path.name.startswith("test_")
                   or path.name.endswith("_test.py") or any(part in {"test", "tests", "testing"} for part in path.parts[:-1])
                   or path.as_posix() == module or path.as_posix().endswith("/" + module))
        if is_test:
            return diagnostic(head, "test")
        # A custom exception can inherit ImportError in a different module.
        # Never import user code to resolve an unknown exception hierarchy.
        qualified = head.partition(":")[0]
        cls = getattr(builtins, kind, None)
        if qualified not in {kind, "builtins." + kind, "json.decoder.JSONDecodeError", "json.JSONDecodeError"}:
            return diagnostic(head, "test")
        if kind != "JSONDecodeError" and not (isinstance(cls, type) and issubclass(cls, Exception)):
            return diagnostic(head, "test")
        return {"classification": "application"}
    return {}


def base_diagnostic_review(base):
    base = base_import_review(base)
    if "import_error" in base:
        return base
    if "diagnostic" not in base:
        if base.get("status") in {"FAIL", "ERROR"} and not base.get("classification"):
            return {**base, "status": "unavailable", "runner_status": base["status"],
                    "reason": "The base failure could not be classified"}
        return base
    phase = base["phase"]
    context = {"collection": "Base test collection failed", "setup": "Base test setup failed",
               "teardown": "Base test teardown failed", "test": "Base test raised an exception"}[phase]
    return {**base, "status": "unavailable", "runner_status": base.get("runner_status", base["status"]),
            "reason": f"{context}. {base['diagnostic']}"}


def base_import_review(base):
    diagnostic = base.get("import_error")
    if not diagnostic and base.get("status") in {"FAIL", "ERROR"}:
        diagnostic = import_exception(base.get("message"))
    if not diagnostic:
        return base
    result = base.get("runner_status", base["status"])
    return {**base, "status": "unavailable", "runner_status": result,
            "import_error": diagnostic,
            "reason": f"Base test stopped on an import error. {diagnostic}"}


TRACEBACK = "Traceback (most recent call last):"
CHAIN = re.compile(r"\n\n(?:During handling of the above exception, another exception occurred:"
                   r"|The above exception was the direct cause of the following exception:)\n\n"
                   r"(?=[ \t]*(?:\+ Exception Group )?Traceback \(most recent call last\):\n)")
FRAME = re.compile(r'^[ \t]+File "[^\n]+", line \d+')
LOADER_TRACE = re.compile(r"(?m)^ImportError: Failed to import test module: [^\n]+\n"
                          r"(?=Traceback \(most recent call last\):\n)")
BUFFERED_OUTPUT = re.compile(r"(?m)^Std(?:out|err):[ \t]*$")
EXCEPTION = re.compile(r"^[A-Za-z_]\w*(?:\.\w+)*(?::.*)?$")


def unittest_sections(trace, *, loader=False):
    """Read every exception of a chain as (header, frames); an unreadable section gives (None, []).

    An exception message can contain text that looks like another section, so a caller
    must judge all of them. Trusting only the last one lets a message decide the verdict.
    """
    trace, *buffered = BUFFERED_OUTPUT.split(trace, maxsplit=1)
    if loader and (wrapped := LOADER_TRACE.search(trace)):
        trace = trace[wrapped.end():]
    sections = [read_section(section) for section in CHAIN.split(trace)]
    if any(CHAIN.search(text) for text in buffered):
        # A message can contain the "Stdout:" line too, so a chain after it may be the real ending.
        sections.append((None, []))
    return sections


def read_section(section):
    lines = section.strip("\n").splitlines()
    if not lines or lines[0] != TRACEBACK:
        return None, []
    frames = []
    found_frame = False
    for line in lines[1:]:
        if frame := re.match(r'^  File "([^"]+)", line (\d+)(?:, in ([^\n]+))?$', line):
            found_frame = True
            if frame[3]:
                frames.append(frame.groups())
        elif not line.startswith((" ", "\t")):
            return (line, frames) if found_frame and EXCEPTION.fullmatch(line) else (None, [])
    return None, []


def unittest_exception(trace, *, loader=False):
    return unittest_sections(trace, loader=loader)[-1][0]
