"""The tool calls this process is running, so shutdown can end each one with an answer.

A ``tools/call`` answers as an event stream whose headers are already sent. The adapter keeps no
event store, so a stream that ends without a result gives an MCP client nothing to resume from and
nothing to fail the call on: it waits out its own per-call timeout. :meth:`InFlightCalls.cut`
cancels every call still running, and each answers :data:`SHUTDOWN_MESSAGE` as a tool error.
"""

from __future__ import annotations

from collections.abc import Awaitable

import anyio
from mcp.server.fastmcp.exceptions import ToolError

SHUTDOWN_MESSAGE = (
    "The MCP adapter shut down before this call returned. Retry it; a call that changes an "
    "environment may already have taken effect."
)


class InFlightCalls:
    def __init__(self) -> None:
        self._scopes: set[anyio.CancelScope] = set()

    async def run[T](self, call: Awaitable[T]) -> T:
        """Await one tool call; a :meth:`cut` while it runs raises the shutdown tool error."""
        with anyio.CancelScope() as scope:
            self._scopes.add(scope)
            try:
                return await call
            finally:
                self._scopes.discard(scope)
        raise ToolError(SHUTDOWN_MESSAGE)

    def cut(self) -> None:
        """Cancel every call in flight. Must run on the event loop the calls run on."""
        for scope in self._scopes:
            scope.cancel()
