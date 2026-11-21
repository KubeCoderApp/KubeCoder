"""Session MCP tools (CT-08..CT-20), driven through the real MCP protocol.

Covers the two layers: the shared lifecycle (two start verbs, list/get/end) and the headless-only
drive tools (send/response/log/interrupt). Asserts the M1 **identity** invariant (the MCP
``session_id`` IS the ① ``name`` — never a UUID / never the empty headless ``session_id``), the
**status/mode bridge** (coarse on the list, fine ``HeadlessStatus`` on a headless ``get_session``,
coarse-not-``None`` on an interactive one), the **display title** carried verbatim onto both
readers' one shape, the M2 **start-cwd resolution**
(project/cwd/neither/both), the interactive-only **first-instruction seed** (its own body field,
alone or beside a resolved cwd; the headless verb takes none), the headless-only **resume** (its own
body field, alone or beside a resolved cwd) and the **conversation id** it round-trips with (carried
beside the handle on both readers, null where the ① shape carries none), the headless **create
knobs** the fleet exposes (agent / model / reasoning-effort, the validated ``NAME=VALUE``
pass-through, the three sandbox knobs and the fleet opt-out, the four unexposed ones absent from
the schema) and the create refusals ① relays, the opt-in **conversation
guard** (every handle-taking tool refuses a handle that now names another conversation — or none —
before it acts), the **headless-only guard**
(the drive tools reject an interactive session), and the **long-poll
streaming consumer** (SSE ``log``* / ``message``* → ``result`` →
``{turn, state, text, conversation_id}``, ``text`` the current turn's messages and
``conversation_id`` read again after the stream, the guard's id standing when that read fails;
``incomplete`` → running; a large ``waitMs`` forwarded; the dedicated streaming client, not the
buffered one). Polling-only: no notification tool is registered.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from kubecoder_mcp.context import build_context
from kubecoder_mcp.controller_client import RESPONSE_STREAM_TIMEOUT
from kubecoder_mcp.waits import WAIT_MS_DEFAULT, WAIT_MS_MAX

from .conftest import (
    call_tool,
    env_json,
    list_tool_names,
    make_context,
    make_settings,
    mcp_session,
    tool_error_text,
)
from .test_env_tools import EXPECTED_ENV_TOOLS
from .test_file_tools import EXPECTED_FILE_TOOLS
from .test_project_tools import EXPECTED_PROJECT_TOOLS
from .test_timer_tools import EXPECTED_TIMER_TOOLS

ENV = "e-1"
NAME = "claude-2"
STATUS_PATH = f"/environments/{ENV}/sessions/{NAME}"
RESPONSE_PATH = f"/environments/{ENV}/sessions/headless/{NAME}/response"

EXPECTED_SESSION_TOOLS = sorted(
    [
        "start_session",
        "start_headless_session",
        "list_sessions",
        "get_session",
        "end_session",
        "send_session_message",
        "get_session_response",
        "get_session_log",
        "interrupt_session",
    ]
)

PROJECT_LIST = {
    "projects": [
        {"project": "root", "description": "App root", "cwd": ".", "repo": "pvginkel/App"},
        {"project": "backend", "description": None, "cwd": "backend", "repo": "pvginkel/App"},
    ]
}
MULTIREPO_ROOT_LIST = {
    "projects": [
        {"project": "root", "description": "App", "cwd": ".", "repo": "pvginkel/App"},
        {"project": "root", "description": "Lib", "cwd": ".", "repo": "pvginkel/Lib"},
    ]
}


# --- helpers ---------------------------------------------------------------------------


def _route(seen: list, table: dict, fallback: httpx.Response | None = None):
    """A recording ``httpx.MockTransport`` handler that dispatches on ``(method, path)``. Every
    request is appended to ``seen``; an unmatched request with no ``fallback`` raises (surfacing as
    an ``isError`` tool result, which the positive assertions catch)."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "method": request.method,
                "path": request.url.path,
                "params": dict(request.url.params),
                "auth": request.headers.get("authorization"),
                "body": request.content,
            }
        )
        resp = table.get((request.method, request.url.path))
        if resp is None:
            if fallback is not None:
                return fallback
            raise AssertionError(f"unexpected request {request.method} {request.url.path}")
        return resp

    return handler


def op_result_json(name: str = NAME, state: str = "running", session_id: str = "uuid-999") -> dict:
    return {"name": name, "state": state, "sessionId": session_id}


def snapshot_json(
    name: str = NAME,
    mode: str = "headless",
    status: str | None = "idle",
    cwd: str = "/work/App",
    title: str | None = None,
    **extra: Any,
) -> dict:
    body: dict[str, Any] = {
        "name": name,
        # Required and never empty on the wire; an untitled session carries its name (R4).
        "title": title or name,
        "mode": mode,
        "cwd": cwd,
        "lastActivityAt": "2026-06-16T18:40:11Z",
    }
    if status is not None:
        body["status"] = status
    body.update(extra)
    return body


def session_view_json(
    name: str,
    state: str,
    mode: str,
    cwd: str,
    title: str | None = None,
    **extra: Any,
) -> dict:
    body: dict[str, Any] = {
        "name": name,
        # Required and never empty on the wire; an untitled session carries its name (R4).
        "title": title or name,
        "state": state,
        "mode": mode,
        "cwd": cwd,
        "lastActivityAt": "2026-06-16T18:40:11Z",
        "working": False,
    }
    body.update(extra)
    return body


def sse(*frames: tuple[str, Any]) -> bytes:
    """Frame ``(event, data)`` pairs as the worker's ``event: <t>\\ndata: <json>\\n\\n`` SSE blocks
    (dicts and scalars both JSON-encoded, mirroring the worker), plus an interleaved keepalive
    comment the consumer must ignore."""
    out = ": keepalive\n\n"
    for event, data in frames:
        out += f"event: {event}\ndata: {json.dumps(data)}\n\n"
    return out.encode()


def _tool_input_schema(context: Any, name: str) -> dict:
    async def _run() -> dict:
        async with mcp_session(context) as session:
            tools = await session.list_tools()
            return next(t.inputSchema for t in tools.tools if t.name == name)

    return asyncio.run(_run())


def _session_info_fields(context: Any, name: str) -> list[str]:
    """The ``SessionInfo`` field list in a tool's derived **output** schema. ``get_session`` returns
    the model directly so its schema is the model's; ``list_sessions`` returns a list, which FastMCP
    wraps in a ``result`` array referencing a ``$defs`` entry."""

    async def _run() -> list[str]:
        async with mcp_session(context) as session:
            tools = await session.list_tools()
            schema = next(t.outputSchema for t in tools.tools if t.name == name)
            return list(schema.get("$defs", {}).get("SessionInfo", schema)["properties"])

    return asyncio.run(_run())


def _response_context(
    sse_bytes: bytes, stream_seen: list, *, snap: dict | None = None, chunk: int | None = None
):
    """A context whose default client answers the headless guard status GET and whose dedicated
    streaming client answers the response SSE — proving the response long-poll rides the streaming
    client, not the buffered one. ``chunk`` serves the body in pieces of that many bytes, as a real
    long-poll arrives in many reads."""
    content: bytes | AsyncIterator[bytes] = sse_bytes
    if chunk is not None:

        async def pieces() -> AsyncIterator[bytes]:
            for start in range(0, len(sse_bytes), chunk):
                yield sse_bytes[start : start + chunk]

        content = pieces()
    default = _route(
        [],
        {
            ("GET", STATUS_PATH): httpx.Response(
                200, json=snap or snapshot_json(status="busy", turn=0)
            )
        },
    )
    stream = _route(
        stream_seen,
        {
            ("GET", RESPONSE_PATH): httpx.Response(
                200, content=content, headers={"content-type": "text/event-stream"}
            )
        },
    )
    return make_context(default, stream_handler=stream)


# --- registration + polling-only -------------------------------------------------------


def test_registers_the_full_tool_surface() -> None:  # env + project + session + timer + file
    context = make_context(lambda request: httpx.Response(200, json=env_json()))
    names = set(list_tool_names(context))
    assert names == (
        set(EXPECTED_ENV_TOOLS)
        | set(EXPECTED_PROJECT_TOOLS)
        | set(EXPECTED_SESSION_TOOLS)
        | set(EXPECTED_TIMER_TOOLS)
        | set(EXPECTED_FILE_TOOLS)
    )
    assert len(names) == 37


def test_polling_only_no_notification_tool() -> None:  # CT-18
    context = make_context(lambda request: httpx.Response(200, json=env_json()))
    names = list_tool_names(context)
    assert not any(
        token in name for name in names for token in ("notif", "push", "subscribe", "watch")
    )


def test_two_distinct_start_verbs_no_interactive_boolean() -> None:  # the two-verb schema signal
    context = make_context(lambda request: httpx.Response(200, json=env_json()))
    names = set(list_tool_names(context))
    assert {"start_session", "start_headless_session"} <= names
    for verb in ("start_session", "start_headless_session"):
        props = _tool_input_schema(context, verb)["properties"]
        assert "interactive" not in props, verb  # split into two verbs, not a boolean
    # The seed is interactive-only (slice 211): a headless client creates, then sends, so its verb
    # stays bare.
    assert set(_tool_input_schema(context, "start_session")["properties"]) == {
        "env",
        "project",
        "cwd",
        "initial_prompt",
    }
    # The resume is headless-only (slice 215): an interactive session takes no `--resume`. The four
    # drive knobs beside it are headless-only for the same reason (slice 216), and so are the
    # sandbox and fleet opt-out knobs (slice 249): an interactive session launches unboxed.
    assert set(_tool_input_schema(context, "start_headless_session")["properties"]) == {
        "env",
        "project",
        "cwd",
        "resume",
        "agent",
        "model",
        "reasoning_effort",
        "env_vars",
        "sandbox",
        "sandbox_writable_dirs",
        "sandbox_read_only_cwd",
        "disable_fleet_admin",
    }


# --- identity (M1) ---------------------------------------------------------------------


def test_start_session_returns_name_not_uuid() -> None:
    seen: list = []
    handler = _route(
        seen,
        {
            ("POST", f"/environments/{ENV}/sessions"): httpx.Response(
                200, json=op_result_json(name="claude-2", session_id="uuid-999")
            )
        },
    )
    context = make_context(handler)

    result = call_tool(context, "start_session", {"env": ENV})

    assert result.isError is False
    assert result.structuredContent == {"session_id": "claude-2"}  # the name, not the UUID
    assert "uuid-999" not in json.dumps(result.structuredContent)
    assert seen[-1]["method"] == "POST"
    assert seen[-1]["path"] == f"/environments/{ENV}/sessions"
    assert seen[-1]["auth"] == "Bearer api-token"


def test_start_headless_returns_name_not_empty_session_id() -> None:
    handler = _route(
        [],
        {
            ("POST", f"/environments/{ENV}/sessions/headless"): httpx.Response(
                200, json=snapshot_json(name="claude-3", status="starting", sessionId="")
            )
        },
    )
    context = make_context(handler)

    result = call_tool(context, "start_headless_session", {"env": ENV})

    assert result.isError is False
    # not the empty ① session_id
    assert result.structuredContent == {"session_id": "claude-3", "agent": None, "model": None}


def test_start_headless_returns_name_not_the_resumed_conversation_id() -> None:
    # The empty-id case above stopped being the only one in slice 215: a resumed create's snapshot
    # carries a real conversation id, so M1 needs pinning where the two values are both non-empty.
    handler = _route(
        [],
        {
            ("POST", f"/environments/{ENV}/sessions/headless"): httpx.Response(
                200, json=snapshot_json(name="claude-3", sessionId="conv-42")
            )
        },
    )
    context = make_context(handler)

    result = call_tool(context, "start_headless_session", {"env": ENV, "resume": "conv-42"})

    assert result.isError is False
    assert result.structuredContent == {"session_id": "claude-3", "agent": None, "model": None}
    assert "conv-42" not in json.dumps(result.structuredContent)


def test_start_headless_reports_the_agent_and_model_it_launched_with() -> None:
    # The launch values the create snapshot carries — what the caller passed, not a resolved one.
    handler = _route(
        [],
        {
            ("POST", f"/environments/{ENV}/sessions/headless"): httpx.Response(
                200, json=snapshot_json(name="claude-3", agent="reviewer", model="claude-opus-5")
            )
        },
    )
    context = make_context(handler)

    result = call_tool(
        context,
        "start_headless_session",
        {"env": ENV, "agent": "reviewer", "model": "claude-opus-5"},
    )

    assert result.structuredContent == {
        "session_id": "claude-3",
        "agent": "reviewer",
        "model": "claude-opus-5",
    }


def test_start_headless_says_claude_decides_an_absent_launch_knob() -> None:
    # Nothing in KubeCoder resolves an omitted agent/model/effort — the worker passes no flag — so
    # no description may call it an environment default.
    context = make_context(lambda request: httpx.Response(200, json=env_json()))
    properties = _tool_input_schema(context, "start_headless_session")["properties"]

    async def _description() -> str:
        async with mcp_session(context) as session:
            tools = await session.list_tools()
            return next(t.description for t in tools.tools if t.name == "start_headless_session")

    description = asyncio.run(_description())

    for knob in ("agent", "model", "reasoning_effort"):
        assert "Claude's own configuration" in properties[knob]["description"], knob
        assert "configured default" not in properties[knob]["description"], knob
    assert "Claude's own default" in description
    assert "{session_id, agent, model}" in description
    assert "configured default" not in description


def test_env_vars_says_kubecoder_sets_the_background_variable_nowhere() -> None:
    # A headless session backgrounds nothing on its own; the pass-through is the one way in.
    context = make_context(lambda request: httpx.Response(200, json=env_json()))
    description = _tool_input_schema(context, "start_headless_session")["properties"]["env_vars"][
        "description"
    ]

    assert "backgrounds nothing" in description
    assert "`CLAUDE_AUTO_BACKGROUND_TASKS`" in description
    assert "KubeCoder sets it nowhere: pass it here" in description


def test_get_session_response_budget_says_to_size_it_for_a_held_turn() -> None:
    context = make_context(lambda request: httpx.Response(200, json=env_json()))
    budget = _tool_input_schema(context, "get_session_response")["properties"]["wait_ms"][
        "description"
    ]

    for phrase in (
        "Size it as though the call holds your turn",
        "moved to the background after two minutes",
        "sub-agent",
        "`CLAUDE_AUTO_BACKGROUND_TASKS`",
    ):
        assert phrase in budget, phrase


def test_incoming_session_id_hits_the_name_path() -> None:  # session_id → ① {name} path param
    seen: list = []
    handler = _route(
        seen, {("DELETE", f"/environments/{ENV}/sessions/claude-7"): httpx.Response(204)}
    )
    context = make_context(handler)

    result = call_tool(context, "end_session", {"env": ENV, "session_id": "claude-7"})

    assert result.isError is False
    assert seen[-1]["method"] == "DELETE"
    assert seen[-1]["path"] == f"/environments/{ENV}/sessions/claude-7"


# --- status / mode bridge (M1) ---------------------------------------------------------


def test_list_sessions_reports_coarse_state_and_name_as_id() -> None:
    body = {
        "sessions": [
            session_view_json("claude", "running", "interactive", "/work/App"),
            session_view_json("claude-2", "stopped", "headless", "/work/App/x"),
        ]
    }
    context = make_context(lambda request: httpx.Response(200, json=body))

    result = call_tool(context, "list_sessions", {"env": ENV})

    rows = result.structuredContent["result"]
    assert rows[0] == {
        "session_id": "claude",
        "conversation_id": None,  # the ① view carries none; the id itself is pinned below
        "title": "claude",  # the helper's default; the title itself is pinned below
        "cwd": "/work/App",
        "status": "running",
        "mode": "interactive",
    }
    assert rows[1]["session_id"] == "claude-2"
    assert rows[1]["status"] == "stopped"  # coarse SessionView.state, not the fine enum
    assert rows[1]["mode"] == "headless"
    assert "project" not in rows[0]  # the 075 ① shapes carry no launch-project field


def test_get_session_headless_surfaces_fine_status() -> None:
    context = make_context(
        lambda request: httpx.Response(
            200, json=snapshot_json(name="claude-2", mode="headless", status="busy")
        )
    )

    result = call_tool(context, "get_session", {"env": ENV, "session_id": "claude-2"})

    assert result.structuredContent == {
        "session_id": "claude-2",
        "conversation_id": None,  # the ① snapshot carries none; the id itself is pinned below
        "title": "claude-2",  # the helper's default; the title itself is pinned below
        "cwd": "/work/App",
        "status": "busy",  # the fine HeadlessStatus, surfaced directly
        "mode": "headless",
        "last_activity_at": "2026-06-16T18:40:11Z",
        "attached": None,
        "turn": None,
        "agent": None,
        "model": None,
    }


def test_get_session_interactive_derives_coarse_status_not_none() -> None:
    body = snapshot_json(name="claude", mode="interactive", status=None, attached=True)
    context = make_context(lambda request: httpx.Response(200, json=body))

    result = call_tool(context, "get_session", {"env": ENV, "session_id": "claude"})

    assert result.structuredContent["status"] == "running"  # coarse; never the raw None
    assert result.structuredContent["mode"] == "interactive"


def test_get_session_forwards_wait_ms() -> None:
    seen: list = []
    handler = _route(seen, {("GET", STATUS_PATH): httpx.Response(200, json=snapshot_json())})
    context = make_context(handler)

    call_tool(context, "get_session", {"env": ENV, "session_id": NAME, "wait_ms": 5000})

    assert seen[-1]["params"]["waitMs"] == "5000"


# --- the display title (slice 126) -----------------------------------------------------
# Every title assertion drives the helpers with an explicit title **distinct from the name**: their
# default is `title or name`, which an adapter mapping the name into the title field would satisfy.


def test_list_sessions_carries_the_view_title() -> None:
    body = {
        "sessions": [
            session_view_json(
                "claude", "running", "interactive", "/work/App", title="Porting the algorithm"
            )
        ]
    }
    context = make_context(lambda request: httpx.Response(200, json=body))

    result = call_tool(context, "list_sessions", {"env": ENV})

    assert result.structuredContent["result"][0]["title"] == "Porting the algorithm"


def test_get_session_carries_the_snapshot_title() -> None:
    body = snapshot_json(name="claude-2", title="Reviewing the deploy chart")
    context = make_context(lambda request: httpx.Response(200, json=body))

    result = call_tool(context, "get_session", {"env": ENV, "session_id": "claude-2"})

    assert result.structuredContent["title"] == "Reviewing the deploy chart"


def test_get_session_widens_the_list_row_to_the_whole_snapshot() -> None:  # D265: gets carry all
    context = make_context(lambda request: httpx.Response(200, json=env_json()))
    row = ["session_id", "conversation_id", "title", "cwd", "status", "mode"]
    assert _session_info_fields(context, "list_sessions") == row
    assert _session_info_fields(context, "get_session") == [
        *row,
        "last_activity_at",
        "attached",
        "turn",
        "agent",
        "model",
    ]


def test_get_session_carries_the_rest_of_the_snapshot() -> None:
    headless = snapshot_json(status="busy", turn=3, agent="reviewer", model="claude-opus-5")
    context = make_context(lambda request: httpx.Response(200, json=headless))

    result = call_tool(context, "get_session", {"env": ENV, "session_id": NAME})

    assert result.structuredContent["turn"] == 3
    assert result.structuredContent["agent"] == "reviewer"
    assert result.structuredContent["model"] == "claude-opus-5"
    assert result.structuredContent["attached"] is None

    interactive = snapshot_json(name="claude", mode="interactive", status=None, attached=True)
    context = make_context(lambda request: httpx.Response(200, json=interactive))

    result = call_tool(context, "get_session", {"env": ENV, "session_id": "claude"})

    assert result.structuredContent["attached"] is True
    assert result.structuredContent["turn"] is None
    assert result.structuredContent["agent"] is None


# --- start-cwd resolution (M2) ---------------------------------------------------------


def test_start_neither_sends_no_cwd_body() -> None:  # neither → no ① cwd (worker's env root)
    seen: list = []
    handler = _route(
        seen,
        {("POST", f"/environments/{ENV}/sessions"): httpx.Response(200, json=op_result_json())},
    )
    context = make_context(handler)

    call_tool(context, "start_session", {"env": ENV})

    assert seen[-1]["body"] == b""


def test_start_cwd_only_passes_verbatim() -> None:
    seen: list = []
    handler = _route(
        seen,
        {("POST", f"/environments/{ENV}/sessions"): httpx.Response(200, json=op_result_json())},
    )
    context = make_context(handler)

    call_tool(context, "start_session", {"env": ENV, "cwd": "App/docs"})

    assert json.loads(seen[-1]["body"]) == {"cwd": "App/docs"}


def test_start_initial_prompt_only_widens_the_no_body_guard() -> None:
    # slice 211: a start seeds an instruction without choosing a cwd, so the body is no longer
    # gated on cwd alone — and `exclude_none` keeps the absent cwd off the wire.
    seen: list = []
    handler = _route(
        seen,
        {("POST", f"/environments/{ENV}/sessions"): httpx.Response(200, json=op_result_json())},
    )
    context = make_context(handler)

    result = call_tool(context, "start_session", {"env": ENV, "initial_prompt": "Run the tests."})

    assert result.isError is False
    assert json.loads(seen[-1]["body"]) == {"initialPrompt": "Run the tests."}


def test_start_cwd_and_initial_prompt_ride_the_same_body() -> None:
    seen: list = []
    handler = _route(
        seen,
        {
            ("GET", f"/environments/{ENV}/projects"): httpx.Response(200, json=PROJECT_LIST),
            ("POST", f"/environments/{ENV}/sessions"): httpx.Response(200, json=op_result_json()),
        },
    )
    context = make_context(handler)

    result = call_tool(
        context,
        "start_session",
        {"env": ENV, "project": "backend", "initial_prompt": "Run the tests."},
    )

    assert result.isError is False
    start_req = [r for r in seen if r["method"] == "POST"][-1]
    # The instruction changes nothing about how `project` resolves to the launch cwd.
    assert json.loads(start_req["body"]) == {
        "cwd": "backend",
        "initialPrompt": "Run the tests.",
    }


def test_start_project_only_resolves_to_component_cwd() -> None:
    seen: list = []
    handler = _route(
        seen,
        {
            ("GET", f"/environments/{ENV}/projects"): httpx.Response(200, json=PROJECT_LIST),
            ("POST", f"/environments/{ENV}/sessions"): httpx.Response(200, json=op_result_json()),
        },
    )
    context = make_context(handler)

    result = call_tool(context, "start_session", {"env": ENV, "project": "backend"})

    assert result.isError is False
    start_req = [r for r in seen if r["method"] == "POST"][-1]
    assert json.loads(start_req["body"]) == {"cwd": "backend"}  # resolved from the project list


def test_start_project_and_cwd_is_error() -> None:
    context = make_context(lambda request: httpx.Response(200, json=op_result_json()))

    result = call_tool(context, "start_session", {"env": ENV, "project": "backend", "cwd": "x"})

    assert "both" in tool_error_text(result).lower()


def test_start_unknown_project_is_error() -> None:
    handler = _route(
        [], {("GET", f"/environments/{ENV}/projects"): httpx.Response(200, json=PROJECT_LIST)}
    )
    context = make_context(handler)

    result = call_tool(context, "start_session", {"env": ENV, "project": "nope"})

    assert "unknown project" in tool_error_text(result)


def test_start_ambiguous_multirepo_root_is_error() -> None:
    handler = _route(
        [],
        {("GET", f"/environments/{ENV}/projects"): httpx.Response(200, json=MULTIREPO_ROOT_LIST)},
    )
    context = make_context(handler)

    result = call_tool(context, "start_headless_session", {"env": ENV, "project": "root"})

    text = tool_error_text(result)
    assert "ambiguous" in text
    assert "multi-repo" in text


# --- the resume + the conversation id (slice 215) ---------------------------------------


def test_headless_neither_cwd_nor_resume_sends_no_body() -> None:
    seen: list = []
    handler = _route(
        seen,
        {
            ("POST", f"/environments/{ENV}/sessions/headless"): httpx.Response(
                200, json=snapshot_json(name="claude-3")
            )
        },
    )
    context = make_context(handler)

    call_tool(context, "start_headless_session", {"env": ENV})

    assert seen[-1]["body"] == b""


def test_headless_resume_only_widens_the_no_body_guard() -> None:
    # The create body was gated on `cwd` alone, so a resume-only create would have dropped the id
    # silently — the same shape slice 211 hit on `initialPrompt`.
    seen: list = []
    handler = _route(
        seen,
        {
            ("POST", f"/environments/{ENV}/sessions/headless"): httpx.Response(
                200, json=snapshot_json(name="claude-3", sessionId="conv-1")
            )
        },
    )
    context = make_context(handler)

    result = call_tool(context, "start_headless_session", {"env": ENV, "resume": "conv-1"})

    assert result.isError is False
    body = json.loads(seen[-1]["body"])
    assert body["resume"] == "conv-1"
    assert "cwd" not in body  # exclude_none keeps the absent cwd off the wire


def test_headless_cwd_and_resume_ride_the_same_body() -> None:
    seen: list = []
    handler = _route(
        seen,
        {
            ("GET", f"/environments/{ENV}/projects"): httpx.Response(200, json=PROJECT_LIST),
            ("POST", f"/environments/{ENV}/sessions/headless"): httpx.Response(
                200, json=snapshot_json(name="claude-3", sessionId="conv-1")
            ),
        },
    )
    context = make_context(handler)

    result = call_tool(
        context, "start_headless_session", {"env": ENV, "project": "backend", "resume": "conv-1"}
    )

    assert result.isError is False
    create = [r for r in seen if r["method"] == "POST"][-1]
    body = json.loads(create["body"])
    # The resume changes nothing about how `project` resolves to the launch cwd.
    assert body["cwd"] == "backend"
    assert body["resume"] == "conv-1"


# --- the headless create knobs (slice 216) ----------------------------------------------


def test_headless_create_knobs_ride_the_create_body() -> None:
    seen: list = []
    handler = _route(
        seen,
        {
            ("POST", f"/environments/{ENV}/sessions/headless"): httpx.Response(
                200, json=snapshot_json(name="claude-3")
            )
        },
    )
    context = make_context(handler)

    result = call_tool(
        context,
        "start_headless_session",
        {
            "env": ENV,
            "agent": "reviewer",
            "model": "opus",
            "reasoning_effort": "high",
            "env_vars": ["A=1", "B=x=y", "C="],
        },
    )

    assert result.isError is False
    body = json.loads(seen[-1]["body"])
    assert body["agent"] == "reviewer"
    assert body["model"] == "opus"
    assert body["reasoningEffort"] == "high"  # the contract's camelCase alias
    # Order preserved, an `=` inside a VALUE never splits the token, an empty VALUE is legal.
    assert body["env"] == ["A=1", "B=x=y", "C="]


def test_headless_env_vars_alone_ride_the_create_body() -> None:
    # `env` is one of the six fields the "asked for nothing" guard compares, so a create whose only
    # knob is the pass-through must still send a body — the shape P6/P7/P8 publish for
    # CLAUDE_AUTO_BACKGROUND_TASKS.
    seen: list = []
    handler = _route(
        seen,
        {
            ("POST", f"/environments/{ENV}/sessions/headless"): httpx.Response(
                200, json=snapshot_json(name="claude-3")
            )
        },
    )
    context = make_context(handler)

    result = call_tool(
        context,
        "start_headless_session",
        {"env": ENV, "env_vars": ["CLAUDE_AUTO_BACKGROUND_TASKS=1"]},
    )

    assert result.isError is False
    body = json.loads(seen[-1]["body"])
    assert body["env"] == ["CLAUDE_AUTO_BACKGROUND_TASKS=1"]


def test_headless_create_leaves_the_unexposed_knobs_unreachable() -> None:
    # The R7-scope ruling: the fleet surface gains exactly the four the complaint names, so these
    # four stay reachable only through the in-pod CLI.
    context = make_context(lambda request: httpx.Response(200, json=snapshot_json()))

    props = set(_tool_input_schema(context, "start_headless_session")["properties"])

    assert props.isdisjoint(
        {
            "disable_slash_commands",
            "strict_mcp_config",
            "mcp_config",
            "enable_cross_session_messaging",
        }
    )


def test_headless_empty_env_vars_still_sends_no_body() -> None:
    # The knobs widened the "asked for nothing" guard; an empty pass-through list is still nothing.
    seen: list = []
    handler = _route(
        seen,
        {
            ("POST", f"/environments/{ENV}/sessions/headless"): httpx.Response(
                200, json=snapshot_json(name="claude-3")
            )
        },
    )
    context = make_context(handler)

    call_tool(context, "start_headless_session", {"env": ENV, "env_vars": []})

    assert seen[-1]["body"] == b""


def test_headless_env_var_token_must_be_name_value() -> None:
    for token in ("NOEQUALS", "=value"):
        seen: list = []
        context = make_context(_route(seen, {}))

        result = call_tool(context, "start_headless_session", {"env": ENV, "env_vars": [token]})

        text = tool_error_text(result)
        assert token in text  # the refusal names the token that failed
        assert "NAME=VALUE" in text
        assert seen == []  # refused before the ① call, as the in-pod CLI refuses before its request


def test_headless_env_var_name_refuses_the_reserved_prefix() -> None:
    # The hole the in-pod CLI closes: KUBECODER_ is the environment's own variable namespace.
    seen: list = []
    context = make_context(_route(seen, {}))

    result = call_tool(
        context,
        "start_headless_session",
        {"env": ENV, "env_vars": ["A=1", "KUBECODER_ENV_TOKEN=stolen"]},
    )

    text = tool_error_text(result)
    assert "KUBECODER_ENV_TOKEN=stolen" in text
    assert "KUBECODER_" in text
    assert seen == []


# --- the sandbox and fleet opt-out knobs (slice 249) ---------------------------------------

SANDBOX_KNOBS = ("sandbox", "sandbox_writable_dirs", "sandbox_read_only_cwd", "disable_fleet_admin")


def _create_route(seen: list, response: httpx.Response | None = None):
    return _route(
        seen,
        {
            ("POST", f"/environments/{ENV}/sessions/headless"): response
            or httpx.Response(200, json=snapshot_json(name="claude-3"))
        },
    )


def test_headless_sandbox_knobs_are_optional() -> None:
    context = make_context(lambda request: httpx.Response(200, json=snapshot_json()))

    schema = _tool_input_schema(context, "start_headless_session")

    assert set(SANDBOX_KNOBS).isdisjoint(schema.get("required", []))


def test_headless_sandbox_knobs_ride_the_create_body() -> None:
    seen: list = []
    context = make_context(_create_route(seen))

    result = call_tool(
        context,
        "start_headless_session",
        {
            "env": ENV,
            "sandbox": True,
            "sandbox_writable_dirs": ["/work/App/out", "/work/scratch", "/work/App/out"],
            "sandbox_read_only_cwd": True,
            "disable_fleet_admin": True,
        },
    )

    assert result.isError is False
    body = json.loads(seen[-1]["body"])
    assert body["sandbox"] is True
    # Order and duplicates preserved: the worker, not the adapter, judges each entry.
    assert body["sandboxWritableDirs"] == ["/work/App/out", "/work/scratch", "/work/App/out"]
    assert body["sandboxReadOnlyCwd"] is True
    assert body["disableFleetAdmin"] is True


def test_headless_each_knob_alone_sends_a_body() -> None:
    # Each knob alone is "asked for something": the guard compares the whole request, so none of
    # them is dropped for riding without the others.
    for args, key, value in (
        ({"sandbox": True}, "sandbox", True),
        ({"sandbox_writable_dirs": ["/work/App/out"]}, "sandboxWritableDirs", ["/work/App/out"]),
        ({"sandbox_read_only_cwd": True}, "sandboxReadOnlyCwd", True),
        ({"disable_fleet_admin": True}, "disableFleetAdmin", True),
    ):
        seen: list = []
        context = make_context(_create_route(seen))

        result = call_tool(context, "start_headless_session", {"env": ENV, **args})

        assert result.isError is False
        assert json.loads(seen[-1]["body"])[key] == value


def test_headless_knobs_at_their_defaults_still_send_no_body() -> None:
    seen: list = []
    context = make_context(_create_route(seen))

    call_tool(
        context,
        "start_headless_session",
        {
            "env": ENV,
            "sandbox": False,
            "sandbox_writable_dirs": [],
            "sandbox_read_only_cwd": False,
            "disable_fleet_admin": False,
        },
    )

    assert seen[-1]["body"] == b""


def test_headless_create_refusal_reaches_the_caller_with_its_cause() -> None:
    # ① relays the worker's create refusals with their type and the worker's title, which names
    # the cause; the caller reads both.
    for status, type_, title in (
        (
            409,
            "capability-unavailable",
            "sandboxing is not enabled for this environment: its pod was composed without "
            "controllerConfig.sandboxAppArmorProfile",
        ),
        (
            422,
            "validation-error",
            'invalid sandbox scope: sandboxWritableDirs entry "/work/gone" does not exist',
        ),
    ):
        seen: list = []
        refusal = httpx.Response(
            status,
            headers={"content-type": "application/problem+json"},
            json={"type": type_, "title": title, "status": status},
        )
        context = make_context(_create_route(seen, refusal))

        result = call_tool(
            context,
            "start_headless_session",
            {"env": ENV, "sandbox_writable_dirs": ["/work/gone"]},
        )

        text = tool_error_text(result)
        assert type_ in text
        assert title in text


def test_get_session_carries_the_conversation_id_beside_the_handle() -> None:
    body = snapshot_json(name="claude-2", sessionId="4f0e-conv")
    context = make_context(lambda request: httpx.Response(200, json=body))

    result = call_tool(context, "get_session", {"env": ENV, "session_id": "claude-2"})

    assert result.structuredContent["conversation_id"] == "4f0e-conv"
    assert result.structuredContent["session_id"] == "claude-2"  # M1: the handle is still the name


def test_list_sessions_carries_the_conversation_id_beside_the_handle() -> None:
    body = {
        "sessions": [
            session_view_json(
                "claude-2", "running", "headless", "/work/App", sessionId="4f0e-conv"
            ),
            session_view_json("claude", "running", "interactive", "/work/App"),
        ]
    }
    context = make_context(lambda request: httpx.Response(200, json=body))

    result = call_tool(context, "list_sessions", {"env": ENV})

    rows = result.structuredContent["result"]
    assert rows[0]["conversation_id"] == "4f0e-conv"
    assert rows[0]["session_id"] == "claude-2"  # M1: the handle is still the name
    assert rows[1]["conversation_id"] is None  # headless-only; the ① view leaves it absent


# --- the conversation guard (R5) -------------------------------------------------------

GUARDED_TOOLS: list[tuple[str, dict]] = [
    ("get_session", {"env": ENV, "session_id": NAME}),
    ("end_session", {"env": ENV, "session_id": NAME}),
    ("send_session_message", {"env": ENV, "session_id": NAME, "text": "hi"}),
    ("get_session_log", {"env": ENV, "session_id": NAME}),
    ("interrupt_session", {"env": ENV, "session_id": NAME}),
]


def test_the_guard_is_on_every_handle_taking_tool_and_optional_there() -> None:
    context = make_context(lambda request: httpx.Response(200, json=env_json()))
    for tool in (
        "get_session",
        "end_session",
        "send_session_message",
        "get_session_response",
        "get_session_log",
        "interrupt_session",
    ):
        schema = _tool_input_schema(context, tool)
        assert "expect_conversation_id" in schema["properties"], tool
        assert "expect_conversation_id" not in schema.get("required", []), tool  # opt-in
    for verb in ("start_session", "start_headless_session"):
        # The start verbs address no existing session, so there is nothing to assert against.
        assert "expect_conversation_id" not in _tool_input_schema(context, verb)["properties"], verb


def test_a_handle_now_naming_another_conversation_is_refused_before_acting() -> None:
    stranger = snapshot_json(name=NAME, sessionId="conv-new")
    for tool, args in GUARDED_TOOLS:
        seen: list = []
        handler = _route(seen, {("GET", STATUS_PATH): httpx.Response(200, json=stranger)})
        context = make_context(handler)

        result = call_tool(context, tool, {**args, "expect_conversation_id": "conv-old"})

        text = tool_error_text(result)
        # A stable slug the caller branches on, distinct from the ① 404 a handle naming
        # nothing at all gets.
        assert "conversation-mismatch" in text, tool
        assert "controller rejected" not in text, tool
        assert "conv-new" in text and "conv-old" in text, tool
        assert [r["method"] for r in seen] == ["GET"], tool  # the op itself was never forwarded


def test_a_session_with_no_conversation_yet_fails_the_assertion() -> None:
    # The post-restart case the guard exists for: the registry is empty (D149), the recycled name
    # goes to a fresh session, and its id stays empty until its first turn.
    fresh = snapshot_json(name=NAME)  # the worker omits `sessionId` while it is unbound
    handler = _route([], {("GET", STATUS_PATH): httpx.Response(200, json=fresh)})
    context = make_context(handler)

    result = call_tool(
        context,
        "send_session_message",
        {"env": ENV, "session_id": NAME, "text": "hi", "expect_conversation_id": "conv-old"},
    )

    text = tool_error_text(result)
    assert "conversation-mismatch" in text
    assert "no conversation yet" in text


def test_an_interactive_stranger_is_refused_as_a_mismatch_not_as_the_wrong_kind() -> None:
    interactive = snapshot_json(name=NAME, mode="interactive", status=None, attached=False)
    handler = _route([], {("GET", STATUS_PATH): httpx.Response(200, json=interactive)})
    context = make_context(handler)

    result = call_tool(
        context,
        "interrupt_session",
        {"env": ENV, "session_id": NAME, "expect_conversation_id": "conv-old"},
    )

    assert "conversation-mismatch" in tool_error_text(result)


def test_get_session_response_refuses_a_mismatch_without_dialing_the_stream() -> None:
    stranger = snapshot_json(name=NAME, status="busy", sessionId="conv-new")
    stream_seen: list = []
    default = _route([], {("GET", STATUS_PATH): httpx.Response(200, json=stranger)})
    context = make_context(default, stream_handler=_route(stream_seen, {}))

    result = call_tool(
        context,
        "get_session_response",
        {"env": ENV, "session_id": NAME, "expect_conversation_id": "conv-old"},
    )

    assert "conversation-mismatch" in tool_error_text(result)
    assert stream_seen == []


def test_a_matching_conversation_passes_the_guard_and_the_call_proceeds() -> None:
    seen: list = []
    handler = _route(
        seen,
        {
            ("GET", STATUS_PATH): httpx.Response(200, json=snapshot_json(sessionId="conv-1")),
            ("POST", f"/environments/{ENV}/sessions/headless/{NAME}/messages"): httpx.Response(202),
        },
    )
    context = make_context(handler)

    result = call_tool(
        context,
        "send_session_message",
        {"env": ENV, "session_id": NAME, "text": "hi", "expect_conversation_id": "conv-1"},
    )

    assert result.isError is False
    assert seen[-1]["method"] == "POST"


def test_the_guard_is_opt_in_and_an_absent_one_changes_nothing() -> None:
    # No assertion passed ⇒ the stranger is addressed exactly as it was before the guard existed,
    # and `end_session` does not even look the session up.
    seen: list = []
    handler = _route(
        seen,
        {
            ("GET", STATUS_PATH): httpx.Response(200, json=snapshot_json(sessionId="conv-new")),
            ("POST", f"/environments/{ENV}/sessions/headless/{NAME}/messages"): httpx.Response(202),
            ("DELETE", STATUS_PATH): httpx.Response(204),
        },
    )
    context = make_context(handler)

    sent = call_tool(context, "send_session_message", {"env": ENV, "session_id": NAME, "text": "x"})
    ended = call_tool(context, "end_session", {"env": ENV, "session_id": NAME})

    assert sent.isError is False and ended.isError is False
    assert [r["method"] for r in seen] == ["GET", "POST", "DELETE"]  # no lookup for the teardown


def test_a_guarded_end_session_reads_the_session_before_tearing_it_down() -> None:
    seen: list = []
    handler = _route(
        seen,
        {
            ("GET", STATUS_PATH): httpx.Response(200, json=snapshot_json(sessionId="conv-1")),
            ("DELETE", STATUS_PATH): httpx.Response(204),
        },
    )
    context = make_context(handler)

    result = call_tool(
        context, "end_session", {"env": ENV, "session_id": NAME, "expect_conversation_id": "conv-1"}
    )

    assert result.isError is False
    assert [r["method"] for r in seen] == ["GET", "DELETE"]


# --- lifecycle wiring ------------------------------------------------------------------


def test_start_verbs_hit_distinct_endpoints() -> None:
    interactive_seen: list = []
    ctx_i = make_context(
        _route(
            interactive_seen,
            {("POST", f"/environments/{ENV}/sessions"): httpx.Response(200, json=op_result_json())},
        )
    )
    call_tool(ctx_i, "start_session", {"env": ENV})
    assert interactive_seen[-1]["path"] == f"/environments/{ENV}/sessions"

    headless_seen: list = []
    ctx_h = make_context(
        _route(
            headless_seen,
            {
                ("POST", f"/environments/{ENV}/sessions/headless"): httpx.Response(
                    200, json=snapshot_json()
                )
            },
        )
    )
    call_tool(ctx_h, "start_headless_session", {"env": ENV})
    assert headless_seen[-1]["path"] == f"/environments/{ENV}/sessions/headless"


# --- headless-only guard (CT-17) -------------------------------------------------------


def test_buffered_drive_tools_reject_interactive_session() -> None:
    interactive = snapshot_json(name=NAME, mode="interactive", status=None, attached=False)
    for tool, args in [
        ("send_session_message", {"env": ENV, "session_id": NAME, "text": "hi"}),
        ("get_session_log", {"env": ENV, "session_id": NAME}),
        ("interrupt_session", {"env": ENV, "session_id": NAME}),
    ]:
        seen: list = []
        handler = _route(seen, {("GET", STATUS_PATH): httpx.Response(200, json=interactive)})
        context = make_context(handler)

        result = call_tool(context, tool, args)

        assert result.isError is True, tool
        assert "interactive" in tool_error_text(result), tool
        assert all("/headless/" not in r["path"] for r in seen), tool  # never forwarded the op


def test_get_session_response_rejects_interactive_without_dialing_stream() -> None:
    interactive = snapshot_json(name=NAME, mode="interactive", status=None)
    stream_seen: list = []
    default = _route([], {("GET", STATUS_PATH): httpx.Response(200, json=interactive)})
    stream = _route(stream_seen, {})
    context = make_context(default, stream_handler=stream)

    result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

    assert "interactive" in tool_error_text(result)
    assert stream_seen == []  # the streaming client was never dialed


# --- drive tools -----------------------------------------------------------------------


def test_send_session_message_posts_and_returns_empty() -> None:
    seen: list = []
    handler = _route(
        seen,
        {
            ("GET", STATUS_PATH): httpx.Response(200, json=snapshot_json(status="idle")),
            (
                "POST",
                f"/environments/{ENV}/sessions/headless/{NAME}/messages",
            ): httpx.Response(202),
        },
    )
    context = make_context(handler)

    result = call_tool(
        context, "send_session_message", {"env": ENV, "session_id": NAME, "text": "do it"}
    )

    assert result.isError is False
    assert result.structuredContent == {}
    post = seen[-1]
    assert post["method"] == "POST"
    assert post["path"] == f"/environments/{ENV}/sessions/headless/{NAME}/messages"
    assert json.loads(post["body"]) == {"message": "do it", "midTurn": False}


def test_send_session_message_carries_the_opt_in_to_the_controller() -> None:
    seen: list = []
    handler = _route(
        seen,
        {
            ("GET", STATUS_PATH): httpx.Response(200, json=snapshot_json(status="busy")),
            ("POST", f"/environments/{ENV}/sessions/headless/{NAME}/messages"): httpx.Response(202),
        },
    )
    context = make_context(handler)

    result = call_tool(
        context,
        "send_session_message",
        {"env": ENV, "session_id": NAME, "text": "also this", "mid_turn": True},
    )

    assert result.isError is False
    assert result.structuredContent == {}
    post = seen[-1]
    assert post["path"] == f"/environments/{ENV}/sessions/headless/{NAME}/messages"
    assert json.loads(post["body"]) == {"message": "also this", "midTurn": True}


def test_the_send_opt_in_is_an_optional_boolean_defaulting_off() -> None:
    context = make_context(lambda request: httpx.Response(200, json=env_json()))

    schema = _tool_input_schema(context, "send_session_message")

    assert schema["properties"]["mid_turn"]["type"] == "boolean"
    assert schema["properties"]["mid_turn"]["default"] is False
    assert "mid_turn" not in schema.get("required", [])


def _busy_send(seen: list, mid_turn: bool | None) -> str:
    """Send to a busy session whose ① send answers ``409 session-busy``; the tool error's text."""
    busy = httpx.Response(
        409,
        json={
            "type": "session-busy",
            "title": "Session busy",
            "status": 409,
            "detail": "one message already in flight",
        },
        headers={"content-type": "application/problem+json"},
    )
    handler = _route(
        seen,
        {
            ("GET", STATUS_PATH): httpx.Response(200, json=snapshot_json(status="busy")),
            ("POST", f"/environments/{ENV}/sessions/headless/{NAME}/messages"): busy,
        },
    )
    context = make_context(handler)
    args = {"env": ENV, "session_id": NAME, "text": "x"}
    if mid_turn is not None:
        args["mid_turn"] = mid_turn

    return tool_error_text(call_tool(context, "send_session_message", args))


def test_send_to_busy_session_is_distinct_busy_error() -> None:
    seen: list = []

    text = _busy_send(seen, None)

    assert json.loads(seen[-1]["body"]) == {"message": "x", "midTurn": False}  # the plain send
    assert "session-busy" in text  # distinct from the env-not-running 409 conflict
    # The hint says what to do instead: the turn in flight is collected, not queued behind.
    assert "mid-turn and the environment is fine" in text
    assert "`get_session_response` before sending again" in text
    assert "`mid_turn: true` adds the message to a running turn instead" in text


def test_an_opted_in_send_refused_busy_names_the_turn_ending() -> None:
    seen: list = []

    text = _busy_send(seen, True)

    assert json.loads(seen[-1]["body"]) == {"message": "x", "midTurn": True}
    assert "session-busy" in text
    # The same hint reads for this send: the turn it would join is ending or being interrupted,
    # so that turn is collected before sending again.
    assert "`get_session_response` before sending again" in text
    assert "refused only while the turn is ending or being interrupted" in text


# The four drive tools and the arguments each takes beyond the handle.
DRIVE_TOOLS = [
    ("send_session_message", {"text": "x"}),
    ("get_session_response", {}),
    ("get_session_log", {}),
    ("interrupt_session", {}),
]


def _problem(status: int, type_: str, title: str) -> httpx.Response:
    return httpx.Response(
        status,
        json={"type": type_, "title": title, "status": status},
        headers={"content-type": "application/problem+json"},
    )


def test_a_drive_tool_on_an_env_that_is_not_running_names_the_restart_recipe() -> None:
    # The gate's `conflict` is what a driver meets once the environment under its session has gone
    # down: the error is where it learns to wait for the env, then resume the conversation.
    conflict = _problem(409, "conflict", "environment is not running")
    for tool, extra in DRIVE_TOOLS:
        context = make_context(lambda request, conflict=conflict: conflict)

        result = call_tool(context, tool, {"env": ENV, "session_id": NAME, **extra})

        text = tool_error_text(result)
        assert "[conflict, status 409]: environment is not running\n" in text, tool
        for phrase in (
            "`get_environment` and `wait: settled`",
            "If that answers `error` or `stopped`, it did not come back",
            "`start_headless_session(resume=<conversation_id>)`",
            'send it "continue"',
        ):
            assert phrase in text, (tool, phrase)


def test_a_drive_tool_with_the_pod_away_says_to_call_again() -> None:
    unreachable = _problem(502, "worker-unreachable", "Worker unreachable")
    for tool, extra in DRIVE_TOOLS:
        context = make_context(lambda request, unreachable=unreachable: unreachable)

        result = call_tool(context, tool, {"env": ENV, "session_id": NAME, **extra})

        text = tool_error_text(result)
        assert "[worker-unreachable, status 502]" in text, tool
        assert "pod is away, as it is during a restart: call this again" in text, tool
        assert "resume=" not in text, tool  # the recipe is the `conflict`'s, not this one's


def test_get_session_response_hints_a_refusal_of_the_stream_itself() -> None:
    # The guard's status read passed; the long-poll is what the pod's departure refuses.
    default = _route(
        [], {("GET", STATUS_PATH): httpx.Response(200, json=snapshot_json(status="busy", turn=0))}
    )
    stream = _route(
        [], {("GET", RESPONSE_PATH): _problem(502, "worker-unreachable", "Worker unreachable")}
    )
    context = make_context(default, stream_handler=stream)

    result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

    assert "call this again" in tool_error_text(result)


def test_a_lifecycle_tool_carries_no_drive_hint() -> None:
    # The hints are the drive tools': the lifecycle reads and the start verbs map a refusal as
    # every other tool does.
    conflict = _problem(409, "conflict", "environment is not running")
    context = make_context(lambda request: conflict)

    result = call_tool(context, "get_session", {"env": ENV, "session_id": NAME})

    text = tool_error_text(result)
    assert text.endswith("[conflict, status 409]: environment is not running")


def test_get_session_log_returns_joined_condensed_text() -> None:
    handler = _route(
        [],
        {
            ("GET", STATUS_PATH): httpx.Response(200, json=snapshot_json()),
            ("GET", f"/environments/{ENV}/sessions/headless/{NAME}/log"): httpx.Response(
                200, json={"lines": ["one", "two", "three"]}
            ),
        },
    )
    context = make_context(handler)

    result = call_tool(context, "get_session_log", {"env": ENV, "session_id": NAME})

    assert result.structuredContent == {"text": "one\ntwo\nthree"}


def test_get_session_log_maps_head_and_tail_direction() -> None:
    def build(seen: list):
        return _route(
            seen,
            {
                ("GET", STATUS_PATH): httpx.Response(200, json=snapshot_json()),
                ("GET", f"/environments/{ENV}/sessions/headless/{NAME}/log"): httpx.Response(
                    200, json={"lines": ["a"]}
                ),
            },
        )

    head_seen: list = []
    call_tool(
        make_context(build(head_seen)),
        "get_session_log",
        {"env": ENV, "session_id": NAME, "head": 5},
    )
    head_req = [r for r in head_seen if r["path"].endswith("/log")][-1]
    assert head_req["params"] == {"head": "5"}  # tail default false → head=N

    tail_seen: list = []
    call_tool(
        make_context(build(tail_seen)),
        "get_session_log",
        {"env": ENV, "session_id": NAME, "head": 5, "tail": True},
    )
    tail_req = [r for r in tail_seen if r["path"].endswith("/log")][-1]
    assert tail_req["params"] == {"tail": "5"}  # tail=true → tail=N


def test_interrupt_session_calls_interrupt() -> None:
    seen: list = []
    handler = _route(
        seen,
        {
            ("GET", STATUS_PATH): httpx.Response(200, json=snapshot_json(status="busy")),
            ("POST", f"/environments/{ENV}/sessions/headless/{NAME}/interrupt"): httpx.Response(
                204
            ),
        },
    )
    context = make_context(handler)

    result = call_tool(context, "interrupt_session", {"env": ENV, "session_id": NAME})

    assert result.isError is False
    assert seen[-1]["method"] == "POST"
    assert seen[-1]["path"] == f"/environments/{ENV}/sessions/headless/{NAME}/interrupt"


# --- get_session_response: the streaming long-poll consumer ----------------------------


def test_get_session_response_maps_result_done_and_forwards_the_shared_budget() -> None:
    stream_seen: list = []
    body = sse(
        ("log", {"line": "thinking", "offset": 10}),
        ("log", {"line": "wrote patch", "offset": 20}),
        ("result", {"turn": 3, "result": "here you go", "isError": False, "interrupted": False}),
    )
    context = _response_context(body, stream_seen)

    result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

    assert result.structuredContent == {
        "turn": 3,
        "state": "done",
        "text": "here you go",
        "conversation_id": None,
    }
    resp_req = [r for r in stream_seen if r["path"] == RESPONSE_PATH][-1]
    # The adapter's one wait budget (slice 216), shared with the env tools' `wait`: 15 minutes.
    assert resp_req["params"]["waitMs"] == str(WAIT_MS_DEFAULT)


def test_get_session_response_maps_error_and_interrupted() -> None:
    for flags, expected in [({"isError": True}, "error"), ({"interrupted": True}, "interrupted")]:
        stream_seen: list = []
        body = sse(("result", {"turn": 4, "result": "n/a", **flags}))
        context = _response_context(body, stream_seen)

        result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

        assert result.structuredContent["state"] == expected, flags
        assert result.structuredContent["turn"] == 4, flags


def test_get_session_response_incomplete_is_running() -> None:
    stream_seen: list = []
    body = sse(("log", {"line": "x", "offset": 5}), ("incomplete", "busy"))
    context = _response_context(body, stream_seen)

    result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

    assert result.structuredContent["state"] == "running"
    assert result.structuredContent["turn"] is None
    assert result.structuredContent["text"] is None


def test_get_session_response_custom_wait_ms_forwarded() -> None:
    stream_seen: list = []
    body = sse(("result", {"turn": 1, "result": "quick"}))
    context = _response_context(body, stream_seen)

    call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME, "wait_ms": 2000})

    resp_req = [r for r in stream_seen if r["path"] == RESPONSE_PATH][-1]
    assert resp_req["params"]["waitMs"] == "2000"


def test_get_session_response_over_long_wait_ms_is_clamped_not_refused() -> None:
    # One budget across the adapter's waiting tools: an over-long ask is clamped to the same
    # 60-minute cap the env waits take, never refused, so a wrong number costs the caller a re-poll
    # rather than an error.
    stream_seen: list = []
    body = sse(("result", {"turn": 1, "result": "quick"}))
    context = _response_context(body, stream_seen)

    result = call_tool(
        context,
        "get_session_response",
        {"env": ENV, "session_id": NAME, "wait_ms": 7_200_000},
    )

    assert result.isError is False
    resp_req = [r for r in stream_seen if r["path"] == RESPONSE_PATH][-1]
    assert resp_req["params"]["waitMs"] == str(WAIT_MS_MAX)


def message(text: str, *, turn: int, offset: int, final: bool = False) -> tuple[str, dict]:
    return ("message", {"text": text, "final": final, "turn": turn, "offset": offset})


def test_get_session_response_text_is_the_turns_messages_in_stream_order() -> None:
    # The stream is read from offset 0, so it holds every turn's frames: the result's turn scopes
    # `text`. Its final messages are the result's own text, so the result adds no section.
    stream_seen: list = []
    body = sse(
        message("Last turn's reply.", turn=2, offset=40, final=True),
        ("log", {"line": "[text] Looking at the", "offset": 70}),
        message("Looking at the failing test.\nIt reads a stale fixture.", turn=3, offset=120),
        ("log", {"line": "[tool] Read", "offset": 140}),
        message("Fixed the fixture.", turn=3, offset=180, final=True),
        message("The suite is green.", turn=3, offset=220, final=True),
        (
            "result",
            {"turn": 3, "result": "Fixed the fixture.\n\nThe suite is green.", "isError": False},
        ),
    )
    context = _response_context(body, stream_seen, snap=snapshot_json(status="idle", turn=3))

    result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

    assert result.structuredContent == {
        "turn": 3,
        "state": "done",
        "text": "Looking at the failing test.\nIt reads a stale fixture."
        "\n\n---\n\nFixed the fixture.\n\n---\n\nThe suite is green.",
        "conversation_id": None,
    }


def test_get_session_response_running_carries_the_in_flight_turns_messages_so_far() -> None:
    # The snapshot counts two finished turns, so the third is in flight; a message does not end
    # the wait, and no offset is sent — a re-poll reads them all again.
    stream_seen: list = []
    body = sse(
        message("Turn two's reply.", turn=2, offset=40, final=True),
        message("Dispatched four agents.", turn=3, offset=90, final=True),
        message("Two are back.", turn=3, offset=130),
        ("incomplete", "busy"),
    )
    context = _response_context(body, stream_seen, snap=snapshot_json(status="busy", turn=2))

    result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

    assert result.structuredContent == {
        "turn": None,
        "state": "running",
        "text": "Dispatched four agents.\n\n---\n\nTwo are back.",
        "conversation_id": None,
    }
    resp_req = [r for r in stream_seen if r["path"] == RESPONSE_PATH][-1]
    assert "offset" not in resp_req["params"]


def test_get_session_response_running_shows_no_earlier_turn_before_the_first_message() -> None:
    stream_seen: list = []
    body = sse(
        message("Turn two's reply.", turn=2, offset=40, final=True),
        ("log", {"line": "[tool] Bash", "offset": 60}),
        ("incomplete", "busy"),
    )
    context = _response_context(body, stream_seen, snap=snapshot_json(status="busy", turn=2))

    result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

    assert result.structuredContent == {
        "turn": None,
        "state": "running",
        "text": None,
        "conversation_id": None,
    }


def test_get_session_response_a_stream_ending_short_keeps_the_messages_read() -> None:
    stream_seen: list = []
    body = sse(message("On it.", turn=1, offset=30))
    context = _response_context(body, stream_seen)

    result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

    assert result.structuredContent == {
        "turn": None,
        "state": "running",
        "text": "On it.",
        "conversation_id": None,
    }


def test_get_session_response_result_text_no_message_carries_closes_the_text() -> None:
    # The worker's own texts reach no message frame; the reply still says why the turn ended.
    cases = [
        (
            [message("Starting the migration.", turn=4, offset=50)],
            {"turn": 4, "result": "session ended before a terminal result", "interrupted": True},
            "interrupted",
            "Starting the migration.\n\n---\n\nsession ended before a terminal result",
        ),
        (
            [],
            {"turn": 4, "result": "spawn failed: exec: claude: not found", "isError": True},
            "error",
            "spawn failed: exec: claude: not found",
        ),
    ]
    for frames, result_frame, state, text in cases:
        stream_seen: list = []
        context = _response_context(sse(*frames, ("result", result_frame)), stream_seen)

        result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

        assert result.structuredContent == {
            "turn": 4,
            "state": state,
            "text": text,
            "conversation_id": None,
        }, state


def test_get_session_response_a_result_without_text_after_messages_adds_nothing() -> None:
    stream_seen: list = []
    body = sse(
        message("Checking the queue.", turn=5, offset=50),
        ("result", {"turn": 5, "interrupted": True}),
    )
    context = _response_context(body, stream_seen)

    result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

    assert result.structuredContent == {
        "turn": 5,
        "state": "interrupted",
        "text": "Checking the queue.",
        "conversation_id": None,
    }


def test_get_session_response_reads_a_message_whose_text_holds_a_unicode_line_break() -> None:
    # The worker's json.Marshal writes U+0085 (NEL) raw; SSE ends a line at CR or LF only, so the
    # frame is one line and every turn's frames still parse.
    stream_seen: list = []
    body = "".join(
        f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"
        for event, data in [
            message("Quoted the file: caf\u00e9\u0085 done.", turn=1, offset=40, final=True),
            message("Read it\u0085again.", turn=2, offset=90, final=True),
            ("result", {"turn": 2, "result": "Read it\u0085again."}),
        ]
    ).encode()
    context = _response_context(body, stream_seen, snap=snapshot_json(status="idle", turn=2))

    result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

    assert result.structuredContent == {
        "turn": 2,
        "state": "done",
        "text": "Read it\u0085again.",
        "conversation_id": None,
    }


def test_get_session_response_reads_a_stream_that_arrives_in_small_reads() -> None:
    # A line cut across reads is carried into the next one — a U+0085 among them, its two UTF-8
    # bytes split — so every frame of the turn still parses, the result frame included.
    frames = [
        message("Turn one's reply.", turn=1, offset=40, final=True),
        message("Reading the caf\u00e9\u0085 fixture.", turn=2, offset=90),
        ("log", {"line": "[tool] Read", "offset": 120}),
        message("It holds\u0085two lines.", turn=2, offset=170, final=True),
        ("result", {"turn": 2, "result": "It holds\u0085two lines."}),
    ]
    body = (
        ": keepalive\n\n"
        + "".join(
            f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            for event, data in frames
        )
    ).encode()
    for size in (1, 2, 3, 7):
        stream_seen: list = []
        context = _response_context(
            body, stream_seen, snap=snapshot_json(status="idle", turn=2), chunk=size
        )

        result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

        assert result.structuredContent == {
            "turn": 2,
            "state": "done",
            "text": "Reading the caf\u00e9\u0085 fixture.\n\n---\n\nIt holds\u0085two lines.",
            "conversation_id": None,
        }, size


def _response_context_reading(statuses: list[httpx.Response], sse_bytes: bytes, status_seen: list):
    """A response context whose status GETs are answered in order — the guard's read, then the read
    after the stream — each one recorded in ``status_seen``."""
    pending = list(statuses)

    def default(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", STATUS_PATH)
        status_seen.append(dict(request.url.params))
        return pending.pop(0)

    stream = _route(
        [],
        {
            ("GET", RESPONSE_PATH): httpx.Response(
                200, content=sse_bytes, headers={"content-type": "text/event-stream"}
            )
        },
    )
    return make_context(default, stream_handler=stream)


def test_get_session_response_carries_the_conversation_read_after_the_stream() -> None:
    # The guard's snapshot is taken before the turn's output arrives: a fresh session's first turn
    # mints its id after it, and a `/clear` re-mints it. The reply carries the later read's id.
    body = sse(
        message("Done.", turn=1, offset=30, final=True),
        ("result", {"turn": 1, "result": "Done."}),
    )
    for before, after in [(None, "conv-1"), ("conv-old", "conv-new")]:
        status_seen: list = []
        statuses = [
            httpx.Response(200, json=snapshot_json(status="busy", turn=0, sessionId=before)),
            httpx.Response(200, json=snapshot_json(status="idle", turn=1, sessionId=after)),
        ]
        context = _response_context_reading(statuses, body, status_seen)

        result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

        assert result.structuredContent == {
            "turn": 1,
            "state": "done",
            "text": "Done.",
            "conversation_id": after,
        }, before
        assert len(status_seen) == 2, before


def test_get_session_response_running_carries_the_conversation_the_read_gives() -> None:
    for held in ["conv-1", None]:
        snap = snapshot_json(status="busy", turn=0, sessionId=held)
        context = _response_context(sse(("incomplete", "busy")), [], snap=snap)

        result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

        assert result.structuredContent == {
            "turn": None,
            "state": "running",
            "text": None,
            "conversation_id": held,
        }, held


def test_get_session_response_keeps_the_turn_when_the_read_after_the_stream_fails() -> None:
    # The reply carries the turn's text; a failed lookup falls back to the guard's id rather than
    # turning the whole reply into an error.
    unreachable = httpx.Response(
        502,
        json={"type": "worker-unreachable", "title": "Worker unreachable", "status": 502},
        headers={"content-type": "application/problem+json"},
    )
    statuses = [
        httpx.Response(200, json=snapshot_json(status="busy", turn=2, sessionId="conv-1")),
        unreachable,
    ]
    body = sse(
        message("Shipped.", turn=3, offset=40, final=True),
        ("result", {"turn": 3, "result": "Shipped."}),
    )
    context = _response_context_reading(statuses, body, [])

    result = call_tool(context, "get_session_response", {"env": ENV, "session_id": NAME})

    assert result.isError is False
    assert result.structuredContent == {
        "turn": 3,
        "state": "done",
        "text": "Shipped.",
        "conversation_id": "conv-1",
    }


def test_get_session_response_describes_what_text_holds() -> None:  # D265
    async def _run() -> str:
        async with mcp_session(make_context(_route([], {}))) as session:
            tools = await session.list_tools()
            return next(t.description for t in tools.tools if t.name == "get_session_response")

    description = " ".join(asyncio.run(_run()).split())

    assert "`text` is every message the session wrote in the current turn" in description
    assert "separated by `\\n\\n---\\n\\n`" in description


def test_response_rides_dedicated_streaming_client() -> None:
    """The response long-poll rides a dedicated streaming client whose read timeout clears the 20s
    worker heartbeat — the buffered clients would kill a quiet-but-alive turn between heartbeats."""
    assert RESPONSE_STREAM_TIMEOUT.read == 60.0
    context = build_context(make_settings())
    try:
        stream_client = context.sessions_stream_controller._client
        assert stream_client is not context.controller._client
        assert stream_client is not context.project_controller._client
        assert stream_client.timeout.read > 20  # exceeds the 20s heartbeat cadence
        assert stream_client in context.http_clients
    finally:
        asyncio.run(context.aclose())
