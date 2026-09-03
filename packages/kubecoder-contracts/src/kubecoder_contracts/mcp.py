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
QUEUE_RESUME_NUDGE_TOOL_NAME = "queue_resume_nudge"


class NotificationToolArgs(CamelModel):
    message: str = Field(
        description="The notification message. Telegram HTML-style markup may be used.",
    )


# The queue-resume-nudge tool takes NO argument: it queues the nudge for the CALLING session,
# which the worker resolves from the request's identity header. Declared as an arg model all the
# same so its schema derives from pydantic like every other tool's. It carries no docstring
# BECAUSE pydantic renders one as the schema's `description`, which would put this note in front
# of the model calling the tool.
class QueueResumeNudgeToolArgs(CamelModel):
    pass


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


def tool_definitions() -> list[McpToolDefinition]:
    """The MCP tool definitions the worker advertises to the in-pod Claude."""
    return [
        McpToolDefinition(
            name=NOTIFICATION_TOOL_NAME,
            description="Send a push notification to the user.",
            argument_schema=_args_schema(NotificationToolArgs),
        ),
        McpToolDefinition(
            name=QUEUE_RESUME_NUDGE_TOOL_NAME,
            description=(
                "Queue a resume nudge for this session. Call it before an action you expect "
                "to restart the environment; when the environment next starts, this session "
                "is resumed and told to continue."
            ),
            argument_schema=_args_schema(QueueResumeNudgeToolArgs),
        ),
    ]
