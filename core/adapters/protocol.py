from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Protocol:
    name: str
    feed: object
    session_reader: object = None
    provider_reader: object = None
    route: str | None = None
    wrapped_api: bool = False
    peer: str | None = None
    companion: object = None
    snapshot_identity: object = None
    final_result: bool = False
    grace: float = 0

    @property
    def local_session(self):
        return self.session_reader is not None

    @property
    def provider_stream(self):
        return self.provider_reader is not None

    @property
    def bounded_cursor(self):
        return self.local_session or self.provider_stream

    def json_options(self):
        return {"parse_float": Decimal} if self.provider_stream else {}

    def raw_line(self, line):
        if not self.provider_stream:
            return line
        if line.startswith(b"data:"):
            line = line[5:].lstrip()
        return b"" if line == b"[DONE]" or line.startswith((b"event:", b":", b"id:", b"retry:")) else line

    def snapshot(self, path):
        return self.snapshot_identity is not None and path.suffix.lower() == ".json"
