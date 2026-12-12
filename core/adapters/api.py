def feed(state, event):
    from agent_log import read_provider_event
    read_provider_event(state, event)


def read(meter, event):
    meter.api(event)
