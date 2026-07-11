"""MCP tool families for the adapter.

Each family registers its tools onto a shared :class:`~mcp.server.fastmcp.FastMCP` via a
``register_*_tools(mcp, context)`` function (see :mod:`kubecoder_mcp.server`). Task 04 ships the
environment family, Task 05 adds the project family, and Task 06 will add the session family the
same way — no transport rework, just another registration call.
"""
