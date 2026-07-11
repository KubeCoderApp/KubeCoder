"""Map a surface-① :class:`ControllerError` onto an MCP **tool error**.

The in-pod worker MCP server returns tool-level errors (``IsError``) so the calling Claude sees a
failure as the *tool's own rejection*, not a transport fault (``worker/internal/mcp/handlers.go``
``toolError``). The north adapter mirrors that: a ``ControllerError`` — a problem+json refusal from
① or the synthesised ``503 controller-unreachable`` transport failure — is re-raised as a
:class:`~mcp.server.fastmcp.exceptions.ToolError`, which FastMCP renders as an ``isError`` tool
result carrying the message below. A *successful* command that merely reports failure (e.g. a
project build with ``ok=false``, Task 05) is NOT an error — it is a normal tool result.
"""

from __future__ import annotations

from collections.abc import Awaitable

from mcp.server.fastmcp.exceptions import ToolError

from ..controller_client import ControllerError


def to_tool_error(exc: ControllerError) -> ToolError:
    """Build the LLM-facing tool error from a controller problem. Includes the stable ``type`` slug
    (so a caller can branch on ``name-conflict`` / ``session-busy`` / ``restart-required`` / …) and
    the human ``detail`` when present."""
    problem = exc.problem
    message = (
        f"controller rejected the request [{problem.type}, status {problem.status}]: "
        f"{problem.title}"
    )
    if problem.detail:
        message = f"{message} — {problem.detail}"
    return ToolError(message)


async def call_controller[T](coro: Awaitable[T]) -> T:
    """Await a controller-client call, converting a :class:`ControllerError` into an MCP tool error.

    Every tool body wraps its single ① call in this helper, so the whole surface maps ① refusals and
    transport failures onto tool errors identically — the tool layer's one place for that mapping.
    """
    try:
        return await coro
    except ControllerError as exc:
        raise to_tool_error(exc) from exc
