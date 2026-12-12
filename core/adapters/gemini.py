from .api import feed
from .protocol import Protocol


def read(meter, event):
    meter.gemini(event)


def snapshot_identity(event):
    if not isinstance(event, dict) or not event.get("sessionId"):
        raise ValueError("Missing Gemini session ID")
    return event["sessionId"]


ADAPTER = Protocol("gemini-session", feed, provider_reader=read, snapshot_identity=snapshot_identity)
