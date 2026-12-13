"""Read the invocation stream emitted by mco 0.13.0, without running mco."""

import json
from pathlib import Path
import stat

name = "mco"


class Stream:
    def __init__(self, route):
        self.route = route
        self.path = Path(route["log"])
        self.offset = 0
        self.identity = None
        self.latest = None

    def discover(self):
        return (self.path,) if self.path.is_file() else ()

    def events(self, since):
        """Read a bounded chunk of complete lines, never retaining raw output."""
        self.offset = since
        if not self.discover():
            return
        if self.path.resolve(strict=True) != self.path or not stat.S_ISREG(self.path.stat().st_mode):
            raise ValueError("Expected a regular local stream")
        with self.path.open("rb") as stream:
            info = self.path.stat()
            self.identity = f"{info.st_dev}:{info.st_ino}"
            if info.st_size < since:
                raise ValueError("Start a new route for a replaced stream")
            stream.seek(since)
            while self.offset - since < 1_048_576:
                line = stream.readline(1_048_577)
                if len(line) > 1_048_576:
                    raise ValueError("Stream line exceeds 1 MiB")
                if not line.endswith(b"\n"):
                    return
                self.offset = stream.tell()
                try:
                    item = json.loads(line.decode("utf-8-sig"))
                except (ValueError, RecursionError):
                    continue
                if not isinstance(item, dict) or not all(
                    item.get(k) == self.route[k] for k in ("invocation_id", "provider", "model")
                ):
                    continue
                if item.get("type") == "invocation_started":
                    state = "started"
                elif item.get("type") == "invocation_finished":
                    state = "finished" if item.get("status") == "success" else "unsuccessful"
                else:
                    continue
                self.latest = {**self.route, "state": state}
                yield self.session_info(self.route["invocation_id"])

    def session_info(self, session_id):
        if session_id == self.route["invocation_id"] and self.latest:
            return self.latest.copy()
        return None
