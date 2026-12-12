def feed(state, event):
    from session_usage import SessionUsage
    session = SessionUsage(state.protocol_name, state.session_data, records=state.request_records)
    state.bind_session_state(session.data)
    try:
        changed = session.project(event)
    except (OSError, ValueError, TypeError):
        state.protocol.append("Invalid session record")
        state.record("protocol_error", "Invalid session record")
        return
    state.session_data = session.data
    state.thread_id = session.data["id"]
    state.usage, state.turns, state.open_turn = (session.data[key] for key in ("usage", "turns", "open"))
    if changed in {"started", "finished", "aborted"}:
        state.record("session." + changed, "Session turn " + changed)
