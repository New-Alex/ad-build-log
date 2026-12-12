from claude_stream import translate
from session_usage import label
from usage_ledger import GENERATION
from .protocol import Protocol


def feed(state, event):
    from agent_log import consume_event
    try:
        normalized = list(translate(event))
    except ValueError as error:
        state.protocol.append(str(error))
        state.record("protocol_error", f"Malformed Claude Code event: {error}")
        return
    generation = None
    if event.get("type") == "assistant":
        state.model = label(event["message"].get("model")) or state.model
        generation = event.get("request_id")
        if isinstance(generation, str) and GENERATION.fullmatch(generation):
            state.openrouter_requests[generation] = None
    for message in normalized:
        if message["type"] == "claude.usage":
            message["generation"] = generation if isinstance(generation, str) and GENERATION.fullmatch(generation) else None
            message["model"] = state.model
        consume_event(state, message)


def companion(ident):
    from session_usage import find_session
    return find_session("claude", ident)


ADAPTER = Protocol("claude", feed, peer="claude-session", companion=companion, final_result=True)
