from .protocol import Protocol
from .local import feed


def read(session, event):
    return session.codex(event)


ADAPTER = Protocol("codex-session", feed, session_reader=read, peer="codex")
