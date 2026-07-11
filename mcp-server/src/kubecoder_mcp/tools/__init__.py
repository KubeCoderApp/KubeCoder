"""MCP tool families for the adapter.

Each family registers its tools onto a shared :class:`~mcp.server.fastmcp.FastMCP` via a
``register_*_tools(mcp, context)`` function (see :mod:`kubecoder_mcp.server`). Task 04 ships the
environment family; Tasks 05/06 add the project and session families the same way — no transport
rework, just another registration call.
"""
