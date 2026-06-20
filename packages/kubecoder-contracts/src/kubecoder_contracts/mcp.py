"""MCP tool definitions the worker advertises to the in-pod Claude.

The pydantic side is the single source of truth: each tool's ``name``, its Claude-facing
``description``, and its argument JSON Schema. The argument schema DERIVES from the
pydantic arg model via ``TypeAdapter(...).json_schema()`` — there is no hand-written second
copy. ``tool_definitions()`` is emitted by the slice-001 codegen as a Go-embeddable
``tooldefs.json`` artifact; the worker embeds and serves it verbatim. No consumer re-lists
the tool names, descriptions, or argument schemas (CN-01).
"""

from __future__ import annotations

from typing import Any

from pydantic import Field, TypeAdapter

from ._base import CamelModel

NOTIFICATION_TOOL_NAME = "notification"
CLEAR_TOOL_NAME = "clear"


class NotificationToolArgs(CamelModel):
    message: str = Field(
        description="The notification message. Telegram HTML-style markup may be used.",
    )


class McpToolDefinition(CamelModel):
    """One MCP tool definition: its name, Claude-facing description, and argument schema."""

    name: str
    description: str
    argument_schema: dict[str, Any]  # → argumentSchema; JSON Schema for the tool's input


def _strip_titles(node: Any) -> None:
    """Recursively remove every ``title`` key from a JSON Schema node, in place.

    Scoped to ``title`` only — ``description``, ``type``, ``required``, ``properties``,
    ``additionalProperties``, etc. are left intact.
    """
    if isinstance(node, dict):
        node.pop("title", None)
        for value in node.values():
            _strip_titles(value)
    elif isinstance(node, list):
        for item in node:
            _strip_titles(item)


def _args_schema(model: type[CamelModel]) -> dict[str, Any]:
    """Derive a tool's argument JSON Schema from its pydantic arg model.

    Strips EVERY ``title`` (the pydantic auto-titles — the class name at the root and the
    per-property field titles) so none leaks into the Claude-facing artifact and the
    committed artifact stays fully decoupled from a class or field rename.
    """
    schema = TypeAdapter(model).json_schema(by_alias=True)
    _strip_titles(schema)
    return schema


def _empty_args_schema() -> dict[str, Any]:
    """A closed empty-object argument schema for a tool that takes no argument."""
    return {"type": "object", "properties": {}, "additionalProperties": False}


def tool_definitions() -> list[McpToolDefinition]:
    """The two MCP tool definitions the worker advertises to the in-pod Claude."""
    return [
        McpToolDefinition(
            name=NOTIFICATION_TOOL_NAME,
            description="Send a push notification to the user.",
            argument_schema=_args_schema(NotificationToolArgs),
        ),
        McpToolDefinition(
            name=CLEAR_TOOL_NAME,
            description="Reset (clear) the calling session's conversation.",
            argument_schema=_empty_args_schema(),
        ),
    ]
