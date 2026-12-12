from .api import feed, read
from .protocol import Protocol

ADAPTER = Protocol("kimi-api", feed, provider_reader=read, route="Moonshot")
