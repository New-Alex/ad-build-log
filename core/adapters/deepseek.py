from .api import feed, read
from .protocol import Protocol

ADAPTER = Protocol("deepseek-api", feed, provider_reader=read, route="DeepSeek")
