from .api import feed, read
from .protocol import Protocol

ADAPTER = Protocol("provider-api", feed, provider_reader=read, wrapped_api=True)
