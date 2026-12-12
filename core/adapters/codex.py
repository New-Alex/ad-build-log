from .protocol import Protocol


def feed(state, event):
    from agent_log import consume_event
    consume_event(state, event)


def companion(ident):
    from session_usage import find_session
    return find_session("codex", ident)


ADAPTER = Protocol("codex", feed, peer="codex-session", companion=companion, grace=2)
