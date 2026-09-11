"""Environment MCP tools (CT-05/CT-19/CT-20/CT-21), driven through the real MCP protocol.

Each test drives a tool with a recording ``httpx.MockTransport`` behind the real controller client,
then asserts the ① endpoint the tool hit (method/URL), that the explicit ``env`` was threaded into
the ① path, that the operator bearer was sent, and that a problem+json refusal surfaces as an MCP
tool error (``isError``)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from kubecoder_contracts import EnvWait
from kubecoder_mcp.context import build_context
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

EXPECTED_ENV_TOOLS = sorted(
    [
        "list_environments",
        "get_environment",
        "create_environment",
        "delete_environment",
        "stop_environment",
        "kill_environment",
        "start_environment",
        "reset_environment",
        "rename_environment",
        "restart_environment",
        "cleanup_repo",
    ]
)


def _tool_input_schema(context: Any, name: str) -> dict:
    async def _run() -> dict:
        async with mcp_session(context) as session:
            tools = await session.list_tools()
            return next(t.inputSchema for t in tools.tools if t.name == name)

    return asyncio.run(_run())


def _tool_description(context: Any, name: str) -> str:
    async def _run() -> str:
        async with mcp_session(context) as session:
            tools = await session.list_tools()
            return next(t.description for t in tools.tools if t.name == name)

    return asyncio.run(_run())


def _tool_output_schema(context: Any, name: str) -> dict:
    async def _run() -> dict:
        async with mcp_session(context) as session:
            tools = await session.list_tools()
            return next(t.outputSchema for t in tools.tools if t.name == name)

    return asyncio.run(_run())


def _recorder(response: httpx.Response, seen: dict) -> object:
    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        seen["params"] = dict(request.url.params)
        seen["body"] = request.content
        return response

    return handler


def test_registers_the_env_tools() -> None:  # CT-05 — the env family is registered
    context = make_context(lambda request: httpx.Response(200, json=env_json()))
    assert set(EXPECTED_ENV_TOOLS).issubset(set(list_tool_names(context)))


def test_get_environment_threads_env_and_sends_bearer() -> None:  # CT-20 / CT-21
    seen: dict = {}
    context = make_context(_recorder(httpx.Response(200, json=env_json("e-99")), seen))

    result = call_tool(context, "get_environment", {"env": "e-99"})

    assert result.isError is False
    assert seen["method"] == "GET"
    assert seen["path"] == "/environments/e-99"
    assert seen["auth"] == "Bearer api-token"
    assert result.structuredContent["envId"] == "e-99"


def test_environment_mode_reaches_the_agent_verbatim() -> None:  # slice 151 (D205)
    # The env tools return the contracts model verbatim, so `mode` costs the adapter no code — what
    # it owes is the proof that an autonomous client can tell a floor pod from the environment its
    # config.yaml declares. Both values, and the declared output schema that tells a client the
    # field exists at all: reading the mode off an env is the ONLY way to know, since a recovery env
    # is `running` with an empty services list like any idle normal one.
    for mode in ("normal", "recovery"):
        seen: dict = {}
        context = make_context(
            _recorder(httpx.Response(200, json=env_json("e-1", mode=mode)), seen)
        )
        result = call_tool(context, "get_environment", {"env": "e-1"})
        assert result.isError is False
        assert result.structuredContent["mode"] == mode
    schema = _tool_output_schema(context, "get_environment")
    assert "mode" in schema["required"]
    assert schema["$defs"]["EnvMode"]["enum"] == ["normal", "recovery"]


def test_ssh_capability_reaches_the_agent_verbatim() -> None:  # slice 170 (V24)
    # The env tools return the contracts model verbatim, so the ssh transport costs the adapter no
    # mapping code — what it owes is the proof that the capability the controller projects is the
    # one an MCP client reads, field for field, plus the declared output schema that tells a client
    # the field exists at all.
    body = env_json("e-1")
    body["capabilities"]["sshd"] = {
        "enabled": True,
        "state": "running",
        "url": "https://kubecoder.home/environments/e-1/ssh/open",
    }
    context = make_context(lambda request: httpx.Response(200, json=body))

    result = call_tool(context, "get_environment", {"env": "e-1"})

    assert result.isError is False
    assert result.structuredContent["capabilities"]["sshd"] == body["capabilities"]["sshd"]
    schema = _tool_output_schema(context, "get_environment")
    assert "sshd" in schema["$defs"]["Capabilities"]["required"]
    assert schema["$defs"]["SshdState"]["enum"] == [
        "disabled",
        "awaiting-identity",
        "starting",
        "running",
        "failed",
    ]


def test_create_environment_sends_repo() -> None:
    seen: dict = {}
    context = make_context(_recorder(httpx.Response(202, json=env_json()), seen))

    result = call_tool(context, "create_environment", {"repo": "pvginkel/DesignAssistant"})

    assert result.isError is False
    assert seen["method"] == "POST"
    assert seen["path"] == "/environments"
    assert json.loads(seen["body"]) == {"repo": "pvginkel/DesignAssistant"}


def test_list_environments_returns_the_whole_envelope_and_passes_filter() -> None:
    seen: dict = {}
    response = httpx.Response(200, json={"items": [env_json()], "unprojectable": ["e-2"]})
    context = make_context(_recorder(response, seen))

    result = call_tool(context, "list_environments", {"status": "running"})

    assert result.isError is False
    assert "status=running" in seen["url"]
    assert len(result.structuredContent["items"]) == 1
    assert result.structuredContent["unprojectable"] == ["e-2"]


def test_list_environments_describes_what_unprojectable_holds() -> None:
    """The tool description is the only thing an agent reads before it calls, so the second class
    the envelope carries has to be named there."""
    context = make_context(_recorder(httpx.Response(200, json={"items": []}), {}))

    description = _tool_description(context, "list_environments")

    assert "unprojectable" in description


def test_lifecycle_tools_post_expected_paths() -> None:
    for tool, path in [
        ("stop_environment", "/environments/e-1/stop"),
        ("kill_environment", "/environments/e-1/kill"),
        ("start_environment", "/environments/e-1/start"),
        ("reset_environment", "/environments/e-1/reset"),
    ]:
        seen: dict = {}
        context = make_context(_recorder(httpx.Response(202, json=env_json()), seen))
        result = call_tool(context, tool, {"env": "e-1"})
        assert result.isError is False, tool
        assert seen["method"] == "POST"
        assert seen["path"] == path


def test_rename_sends_name_body() -> None:
    seen: dict = {}
    context = make_context(
        _recorder(httpx.Response(200, json=env_json("e-1", "running", name="My Env")), seen)
    )

    result = call_tool(context, "rename_environment", {"env": "e-1", "name": "My Env"})

    assert result.isError is False
    assert seen["path"] == "/environments/e-1/rename"
    assert json.loads(seen["body"]) == {"name": "My Env"}
    assert result.structuredContent["name"] == "My Env"


def test_restart_is_a_bodyless_tool_returning_the_environment() -> None:
    # Slice 152: there is no mode left to choose, and the tool posts the bodyless route, returning
    # the Environment like every other lifecycle tool. Its only other arguments are the wait pair
    # (slice 216), which rides the query string.
    seen: dict = {}
    context = make_context(_recorder(httpx.Response(202, json=env_json("e-1", "running")), seen))

    result = call_tool(context, "restart_environment", {"env": "e-1"})

    assert result.isError is False
    assert seen["path"] == "/environments/e-1/restart"
    assert not seen["body"]
    assert result.structuredContent["envId"] == "e-1"
    assert set(_tool_input_schema(context, "restart_environment")["properties"]) == {
        "env",
        "wait",
        "wait_ms",
    }


def test_cleanup_repo_is_a_single_arg_bulk_tool() -> None:
    # 103: the MCP tool follows the endpoint to the bulk form — `env` is its ONLY argument, so an
    # agent cannot aim it at one copy, and one call removes every copy the env reports. Exercised
    # through the real MCP protocol, which is how this suite tests the tool surface.
    seen: dict = {}
    context = make_context(_recorder(httpx.Response(200, json=env_json(removedCopies=[])), seen))

    result = call_tool(context, "cleanup_repo", {"env": "e-1"})

    assert result.isError is False
    assert seen["path"] == "/environments/e-1/repos/cleanup"
    assert seen["body"] == b""  # bodyless: there is no per-copy selector to send


def test_cleanup_repo_takes_no_selector_arguments() -> None:
    # 103: the retired (kind, location) selector is GONE from the agent-facing schema, not merely
    # ignored by the client — an autonomous caller reads this schema to decide how to call the
    # tool, so a lingering argument would advertise a targeting ability that no longer exists.
    schema = _tool_input_schema(make_context(_recorder(httpx.Response(200), {})), "cleanup_repo")
    assert set(schema["properties"]) == {"env"}
    assert schema["required"] == ["env"]


def test_delete_already_gone_is_success_with_no_env() -> None:
    gone = {"type": "not-found", "title": "gone", "status": 404}
    context = make_context(lambda request: httpx.Response(404, json=gone))

    result = call_tool(context, "delete_environment", {"env": "e-1"})

    assert result.isError is False  # 404-on-delete is success
    assert result.structuredContent == {"result": None}


def test_problem_json_becomes_tool_error_with_type_slug() -> None:  # CT: ① refusal → MCP tool error
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "type": "admission-blocked",
                "title": "Node at capacity",
                "status": 409,
                "detail": "5/5 environments running",
            },
            headers={"content-type": "application/problem+json"},
        )

    context = make_context(handler)
    result = call_tool(context, "create_environment", {"repo": "pvginkel/x"})

    text = tool_error_text(result)
    assert "admission-blocked" in text
    assert "Node at capacity" in text
    assert "5/5 environments running" in text


def test_transport_failure_becomes_tool_error() -> None:  # synthesised 503 → tool error
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    context = make_context(handler)
    result = call_tool(context, "get_environment", {"env": "e-1"})

    assert "controller-unreachable" in tool_error_text(result)


def test_env_is_required() -> None:  # CT-20 — no implicit "current env"
    context = make_context(lambda request: httpx.Response(200, json=env_json()))
    result = call_tool(context, "get_environment", {})
    assert result.isError is True


# --- the wait argument (slice 216) ------------------------------------------------------

# The five tools ①'s `wait` lands on: the four that schedule a bring-up, plus the single-env get.
WAIT_TOOLS = [
    ("get_environment", {"env": "e-1"}, "GET", "/environments/e-1"),
    ("create_environment", {"repo": "pvginkel/DesignAssistant"}, "POST", "/environments"),
    ("start_environment", {"env": "e-1"}, "POST", "/environments/e-1/start"),
    ("reset_environment", {"env": "e-1"}, "POST", "/environments/e-1/reset"),
    ("restart_environment", {"env": "e-1"}, "POST", "/environments/e-1/restart"),
]


def test_wait_forwards_the_level_and_budget_on_the_long_client() -> None:
    # The adapter stays wiring (D151): the predicate lives in the controller and the tool forwards
    # `wait`/`waitMs` as the query pair ① answers. Which client it rides is a CORRECTNESS property
    # — on the default 15s one a healthy wait dies mid-flight as a spurious `503
    # controller-unreachable`, so a waiting call must be seen by the long-read transport and by no
    # other.
    for tool, args, method, path in WAIT_TOOLS:
        default_seen: dict = {}
        wait_seen: dict = {}
        context = make_context(
            _recorder(httpx.Response(200, json=env_json()), default_seen),
            env_wait_handler=_recorder(httpx.Response(200, json=env_json()), wait_seen),
        )

        result = call_tool(context, tool, {**args, "wait": "settled"})

        assert result.isError is False, tool
        assert wait_seen["method"] == method, tool
        assert wait_seen["path"] == path, tool
        assert wait_seen["params"] == {"wait": "settled", "waitMs": str(WAIT_MS_DEFAULT)}, tool
        assert default_seen == {}, tool  # a waiting call NEVER rides the default 15s client


def test_without_a_wait_the_call_is_what_it_always_was() -> None:
    # The wait is opt-in: absent it, every one of the five sends no `wait`/`waitMs` at all and stays
    # on the 15s buffered client, so an operator's by-hand start still fails fast instead of sitting
    # there.
    for tool, args, method, path in WAIT_TOOLS:
        default_seen: dict = {}
        wait_seen: dict = {}
        context = make_context(
            _recorder(httpx.Response(200, json=env_json()), default_seen),
            env_wait_handler=_recorder(httpx.Response(200, json=env_json()), wait_seen),
        )

        result = call_tool(context, tool, args)

        assert result.isError is False, tool
        assert default_seen["method"] == method, tool
        assert default_seen["path"] == path, tool
        assert default_seen["params"] == {}, tool
        assert wait_seen == {}, tool


def test_over_long_wait_ms_is_clamped_to_the_cap_not_refused() -> None:
    # The ruling's point: a wrong number costs the caller a snapshot, not an error. The clamp is
    # ①'s own ceiling, so the adapter never sends a `waitMs` the controller would have to cut down.
    wait_seen: dict = {}
    context = make_context(
        _recorder(httpx.Response(200, json=env_json()), {}),
        env_wait_handler=_recorder(httpx.Response(200, json=env_json()), wait_seen),
    )

    result = call_tool(
        context, "start_environment", {"env": "e-1", "wait": "ready", "wait_ms": 7_200_000}
    )

    assert result.isError is False
    assert wait_seen["params"]["waitMs"] == str(WAIT_MS_MAX)


def test_expired_wait_is_an_answer_not_an_error() -> None:
    # An expired budget comes back as the route's own success carrying the current state with the
    # level unmet. The adapter hands that to the caller as a normal result — the caller re-polls,
    # so treating it as a failure here would cost a driver the whole point of the wait.
    context = make_context(lambda request: httpx.Response(202, json=env_json(status="starting")))

    result = call_tool(context, "start_environment", {"env": "e-1", "wait": "settled"})

    assert result.isError is False
    assert result.structuredContent["status"] == "starting"


def test_wait_argument_is_the_contracts_enum() -> None:
    # CT-21: the levels are `kubecoder_contracts.EnvWait`, not a set restated in the adapter, so the
    # schema an agent reads cannot drift from the one ① answers.
    context = make_context(_recorder(httpx.Response(200, json=env_json()), {}))

    schema = _tool_input_schema(context, "get_environment")

    assert schema["$defs"]["EnvWait"]["enum"] == [level.value for level in EnvWait]
    assert schema["properties"]["wait"]["default"] == "none"
    assert schema["required"] == ["env"]  # the wait pair is optional on every tool that takes it


def test_only_the_five_wait_bearing_tools_take_a_wait() -> None:
    # `stop`/`kill` take no wait (there is no "stopped" predicate) and the read-only / naming tools
    # schedule nothing to wait for. An advertised argument the surface does not answer would send a
    # driver waiting on a call that returns at once.
    context = make_context(_recorder(httpx.Response(200, json=env_json()), {}))
    waiting = {tool for tool, _args, _method, _path in WAIT_TOOLS}

    for tool in EXPECTED_ENV_TOOLS:
        properties = set(_tool_input_schema(context, tool)["properties"])
        assert ("wait" in properties) is (tool in waiting), tool
        assert ("wait_ms" in properties) is (tool in waiting), tool


def test_wait_description_carries_the_levels_and_the_expiry() -> None:
    # The argument description IS the MCP-visible schema — it is the only place a driver learns what
    # each level means and that an expired wait is a re-poll rather than a failure.
    context = make_context(_recorder(httpx.Response(200, json=env_json()), {}))

    description = _tool_input_schema(context, "get_environment")["$defs"]["EnvWait"]["description"]
    wait_description = _tool_input_schema(context, "get_environment")["properties"]["wait"][
        "description"
    ]
    budget = _tool_input_schema(context, "get_environment")["properties"]["wait_ms"]["description"]

    assert "running" in description  # the contracts enum's own gloss of the two levels
    assert "setup" in description
    for phrase in ("BLOCKS", "not a failure", "answers at once"):
        assert phrase in wait_description
    assert str(WAIT_MS_MAX) in budget


def test_build_context_gives_the_wait_a_long_read_client() -> None:
    """A held env call rides a dedicated controller client whose read timeout clears both ①'s own
    60-minute wait cap and the controller ingress's 3900s hop above it, so the innermost bound is
    ①'s and a long wait is answered rather than cut short here as a spurious 503."""
    context = build_context(make_settings())
    try:
        assert context.env_wait_controller._client.timeout.read > 3900
        assert context.env_wait_controller._client is not context.controller._client
    finally:
        asyncio.run(context.aclose())


# --- slimmer replies: setup output tails (slice 216) -------------------------------------

# One failed step with a real tail — the shape a long fleet pass pays for on every call.
SETUP_BLOB = {
    "overall": "failed",
    "steps": [
        {
            "name": "apt-install",
            "command": "apt-get install -y postgresql-client",
            "status": "failed",
            "outputTail": "E: Unable to locate package postgresql-client",
        },
        {"name": "npm-ci", "command": "npm ci", "status": "skipped", "outputTail": ""},
    ],
}


def test_get_environment_blanks_the_setup_tails_by_default() -> None:
    # The default reply keeps every step's name, command and status — the failed-step signal — and
    # drops only the captured output, which is what costs the context. Presentation only: the reply
    # is still the contracts `Environment` (CT-21), the same field blanked, not a fleet-local shape.
    context = make_context(lambda request: httpx.Response(200, json=env_json(setup=SETUP_BLOB)))

    result = call_tool(context, "get_environment", {"env": "e-1"})

    assert result.isError is False
    steps = result.structuredContent["setup"]["steps"]
    assert [step["name"] for step in steps] == ["apt-install", "npm-ci"]
    assert [step["status"] for step in steps] == ["failed", "skipped"]
    assert steps[0]["command"] == "apt-get install -y postgresql-client"
    assert [step["outputTail"] for step in steps] == ["", ""]
    assert result.structuredContent["setup"]["overall"] == "failed"


def test_get_environment_carries_the_tails_when_asked() -> None:
    # The one call that can produce them: a driver that saw a failed step asks for its output.
    seen: dict = {}
    context = make_context(_recorder(httpx.Response(200, json=env_json(setup=SETUP_BLOB)), seen))

    result = call_tool(context, "get_environment", {"env": "e-1", "include_setup_output": True})

    assert result.isError is False
    assert seen["path"] == "/environments/e-1"  # ① is unchanged — nothing is asked of it
    assert seen["params"] == {}
    tails = [step["outputTail"] for step in result.structuredContent["setup"]["steps"]]
    assert tails == ["E: Unable to locate package postgresql-client", ""]


def test_get_environment_with_no_setup_status_is_unchanged() -> None:
    # A stopped env, or one whose worker has not written a setup status yet, has no blob to blank.
    context = make_context(lambda request: httpx.Response(200, json=env_json("e-1")))

    result = call_tool(context, "get_environment", {"env": "e-1"})

    assert result.isError is False
    assert result.structuredContent["setup"] is None


def test_list_environments_never_carries_setup_output() -> None:
    # The fleet list is the reply a long pass makes most often, and it has no opt-in: every item's
    # tails are blank, whatever the steps printed. The envelope's second class survives the shaping.
    response = httpx.Response(
        200,
        json={
            "items": [env_json("e-1", setup=SETUP_BLOB), env_json("e-2", setup=SETUP_BLOB)],
            "unprojectable": ["e-3"],
        },
    )
    context = make_context(_recorder(response, {}))

    result = call_tool(context, "list_environments", {})

    assert result.isError is False
    for item in result.structuredContent["items"]:
        assert [step["name"] for step in item["setup"]["steps"]] == ["apt-install", "npm-ci"]
        assert [step["outputTail"] for step in item["setup"]["steps"]] == ["", ""]
    assert result.structuredContent["unprojectable"] == ["e-3"]


def test_only_get_environment_offers_the_setup_output_opt_in() -> None:
    # `list_environments` has no switch to advertise, and no other env tool is in this business —
    # an argument on a tool that ignored it would send a driver looking for output it cannot get.
    context = make_context(_recorder(httpx.Response(200, json=env_json()), {}))

    for tool in EXPECTED_ENV_TOOLS:
        properties = _tool_input_schema(context, tool)["properties"]
        assert ("include_setup_output" in properties) is (tool == "get_environment"), tool

    assert (
        _tool_input_schema(context, "get_environment")["properties"]["include_setup_output"][
            "default"
        ]
        is False
    )


def test_both_descriptions_say_a_blank_tail_means_suppressed() -> None:
    # A caller cannot tell "no output" from "output suppressed" by looking at the reply, so both
    # tool descriptions have to say which call carries the tails and how to ask for them.
    context = make_context(_recorder(httpx.Response(200, json=env_json()), {}))

    list_description = _tool_description(context, "list_environments")
    get_description = _tool_description(context, "get_environment")
    opt_in = _tool_input_schema(context, "get_environment")["properties"]["include_setup_output"][
        "description"
    ]

    assert "include_setup_output" in list_description
    assert "include_setup_output" in get_description
    assert "EMPTY" in list_description and "EMPTY" in get_description
    assert "suppressed" in opt_in
