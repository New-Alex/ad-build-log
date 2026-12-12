from .api import feed
from .protocol import Protocol


def read(meter, event):
    meter.cursor(event)


ADAPTER = Protocol("cursor-usage", feed, provider_reader=read, route="Cursor")
