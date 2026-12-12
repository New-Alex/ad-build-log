"""Supported local log formats, in CLI display order."""

from . import claude, claude_session, codex, codex_session, cursor, deepseek, gemini, kimi, provider

REGISTRY = {
    adapter.name: adapter
    for adapter in (codex.ADAPTER, claude.ADAPTER, codex_session.ADAPTER, claude_session.ADAPTER,
                    gemini.ADAPTER, kimi.ADAPTER, deepseek.ADAPTER, provider.ADAPTER, cursor.ADAPTER)
}
