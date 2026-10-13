"""MCP tool families for the adapter.

Each family registers its tools onto a shared :class:`~mcp.server.fastmcp.FastMCP` via a
``register_*_tools(mcp, context)`` function (see :mod:`kubecoder_mcp.server`): the environment,
project, session, timer and file families. A new family is another registration call, with no
transport rework.
"""
