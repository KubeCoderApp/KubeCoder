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

from .conftest import (
    call_tool,
    env_json,
    list_tool_names,
    make_context,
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


def test_restart_is_a_single_arg_bodyless_tool_returning_the_environment() -> None:
    # Slice 152: the tool has `env` and nothing else — there is no mode left to choose — and it
    # posts the bodyless route, returning the Environment like every other lifecycle tool.
    seen: dict = {}
    context = make_context(_recorder(httpx.Response(202, json=env_json("e-1", "running")), seen))

    result = call_tool(context, "restart_environment", {"env": "e-1"})

    assert result.isError is False
    assert seen["path"] == "/environments/e-1/restart"
    assert not seen["body"]
    assert result.structuredContent["envId"] == "e-1"
    assert set(_tool_input_schema(context, "restart_environment")["properties"]) == {"env"}


def test_cleanup_repo_is_a_single_arg_bulk_tool() -> None:
    # 103: the MCP tool follows the endpoint to the bulk form — `env` is its ONLY argument, so an
    # agent cannot aim it at one copy, and one call removes every copy the env reports. Exercised
    # through the real MCP protocol, which is how this suite tests the tool surface.
    seen: dict = {}
    context = make_context(_recorder(httpx.Response(200, json=env_json()), seen))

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
