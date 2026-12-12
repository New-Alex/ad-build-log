from .protocol import Protocol
from .local import feed


def read(session, event):
    return session.claude(event)


ADAPTER = Protocol("claude-session", feed, session_reader=read, peer="claude")
