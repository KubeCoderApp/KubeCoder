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

from kubecoder_contracts import ENV_WAIT_OUTCOME_HEADER, EnvWait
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


def _held(outcome: str, body: dict | None = None) -> httpx.Response:
    """①'s answer to a call that held a wait: the body plus the `KubeCoder-Wait` header."""
    return httpx.Response(200, json=body or env_json(), headers={ENV_WAIT_OUTCOME_HEADER: outcome})


def _tool_descriptions(context: Any) -> dict[str, str]:
    async def _run() -> dict[str, str]:
        async with mcp_session(context) as session:
            tools = await session.list_tools()
            return {t.name: t.description for t in tools.tools}

    return asyncio.run(_run())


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


def test_the_capacity_exemption_reaches_the_agent() -> None:  # slice 246 (R12)
    # The contracts model verbatim again: an MCP caller learns an env's exemption off
    # `get_environment`, and the declared output schema names the member.
    capabilities = {**env_json()["capabilities"], "capacityExempt": {"enabled": True}}
    context = make_context(
        lambda request: httpx.Response(200, json=env_json("e-1", capabilities=capabilities))
    )
    result = call_tool(context, "get_environment", {"env": "e-1"})
    assert result.isError is False
    assert result.structuredContent["capabilities"]["capacityExempt"] == {"enabled": True}
    schema = _tool_output_schema(context, "get_environment")
    assert "capacityExempt" in schema["$defs"]["Capabilities"]["required"]


def test_last_env_activity_reaches_the_agent_on_both_reads() -> None:  # slice 243 (R1–R3)
    # The sweep filters on one field in one call: `list_environments` carries it on every row, and
    # `get_environment` returns it with the rest of the contracts model. Both declared output
    # schemas name it — a required field that may be null, so its absence is never a reading.
    when = "2026-10-08T21:14:03Z"
    listing = {
        "items": [env_json("e-1", lastEnvActivity=when), env_json("e-2", status="stopped")],
        "unprojectable": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/environments":
            return httpx.Response(200, json=listing)
        return httpx.Response(200, json=env_json("e-1", lastEnvActivity=when))

    context = make_context(handler)

    rows = call_tool(context, "list_environments", {}).structuredContent["items"]
    got = call_tool(context, "get_environment", {"env": "e-1"}).structuredContent

    assert [row["last_env_activity"] for row in rows] == [when, None]
    assert got["lastEnvActivity"] == when
    row_schema = _tool_output_schema(context, "list_environments")["$defs"]["EnvironmentRow"]
    assert "last_env_activity" in row_schema["required"]
    assert "lastEnvActivity" in _tool_output_schema(context, "get_environment")["required"]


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
    assert json.loads(seen["body"]) == {
        "repo": "pvginkel/DesignAssistant",
        "managed": False,
        "name": None,
    }
    # The operation's own result and nothing else — never the environment record (D265).
    assert result.structuredContent == {
        "env_id": "e-1",
        "name": None,
        "wait_ended": "no-wait",
        "status": "running",
        "status_reason": None,
        "failed_setup_steps": [],
        "error_issues": [],
    }


def test_create_environment_forwards_managed_and_name() -> None:  # slice 250 (R3, R12)
    seen: dict = {}
    created = env_json(name="Pilot 1", managedBy="mcp")
    context = make_context(_recorder(httpx.Response(202, json=created), seen))

    result = call_tool(
        context,
        "create_environment",
        {"repo": "pvginkel/DesignAssistant", "managed": True, "name": "Pilot 1"},
    )

    assert result.isError is False
    assert json.loads(seen["body"]) == {
        "repo": "pvginkel/DesignAssistant",
        "managed": True,
        "name": "Pilot 1",
    }
    assert result.structuredContent["name"] == "Pilot 1"


def test_create_environment_name_conflict_is_a_tool_error() -> None:  # slice 250 (R12)
    conflict = {"type": "name-conflict", "title": "Name already in use", "status": 409}
    context = make_context(lambda _request: httpx.Response(409, json=conflict))

    result = call_tool(context, "create_environment", {"repo": "pvginkel/x", "name": "Taken"})

    assert "name-conflict" in tool_error_text(result)


def test_create_environment_describes_managed_and_name() -> None:  # slice 250 (R3, R12)
    # Both are optional and off by default, and the argument descriptions are where a caller learns
    # that the manager recorded is this adapter's one client, not the caller behind it.
    context = make_context(_recorder(httpx.Response(202, json=env_json()), {}))

    properties = _tool_input_schema(context, "create_environment")["properties"]

    assert properties["managed"]["default"] is False
    assert properties["name"]["default"] is None
    assert "`mcp`" in properties["managed"]["description"]
    assert "name-conflict" in properties["name"]["description"]
    assert "`managed`" in _tool_description(context, "create_environment")


def test_list_environments_filters_on_the_managing_client() -> None:  # slice 250 (R3)
    seen: dict = {}
    response = httpx.Response(200, json={"items": [], "unprojectable": []})
    context = make_context(_recorder(response, seen))

    call_tool(context, "list_environments", {"status": "running", "managed_by": "pilot"})
    assert seen["params"] == {"status": "running", "managedBy": "pilot"}

    call_tool(context, "list_environments", {})
    assert seen["params"] == {}

    description = _tool_input_schema(context, "list_environments")["properties"]["managed_by"]
    assert "`mcp`" in description["description"]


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


def test_stop_kill_delete_reply_with_a_plain_ok() -> None:
    # D265: an operation with nothing to report answers `{}` — whatever ① put in the body.
    for tool, method in [
        ("stop_environment", "POST"),
        ("kill_environment", "POST"),
        ("delete_environment", "DELETE"),
    ]:
        seen: dict = {}
        context = make_context(
            _recorder(httpx.Response(202, json=env_json(setup=SETUP_BLOB)), seen)
        )
        result = call_tool(context, tool, {"env": "e-1"})
        assert result.isError is False, tool
        assert seen["method"] == method, tool
        assert result.structuredContent == {}, tool


def _rename_handler(seen: list, before: dict, after: dict, after_status: int = 200) -> object:
    """The read-then-rename pair: the GET answers ``before``, the rename POST ``after``."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.content))
        if request.method == "GET":
            return httpx.Response(200, json=before)
        return httpx.Response(after_status, json=after)

    return handler


def test_rename_reads_the_old_name_then_reports_both() -> None:
    seen: list = []
    context = make_context(_rename_handler(seen, env_json(name="Old Env"), env_json(name="My Env")))

    result = call_tool(context, "rename_environment", {"env": "e-1", "name": "My Env"})

    assert result.isError is False
    assert [(method, path) for method, path, _ in seen] == [
        ("GET", "/environments/e-1"),
        ("POST", "/environments/e-1/rename"),
    ]
    assert json.loads(seen[1][2]) == {"name": "My Env"}
    assert result.structuredContent == {"old_name": "Old Env", "new_name": "My Env"}


def test_rename_reports_no_name_as_null_on_either_side() -> None:
    # A first naming has no old name and a clear leaves no new one; both read as absent.
    for before, after, name, expected in [
        (env_json(), env_json(name="Fresh"), "Fresh", {"old_name": None, "new_name": "Fresh"}),
        (env_json(name="Old Env"), env_json(), "", {"old_name": "Old Env", "new_name": None}),
    ]:
        context = make_context(_rename_handler([], before, after))
        result = call_tool(context, "rename_environment", {"env": "e-1", "name": name})
        assert result.structuredContent == expected, name


def test_rename_conflict_is_a_tool_error() -> None:
    conflict = {"type": "name-conflict", "title": "Name already in use", "status": 409}
    context = make_context(_rename_handler([], env_json(name="Old Env"), conflict, 409))

    result = call_tool(context, "rename_environment", {"env": "e-1", "name": "Taken"})

    assert "name-conflict" in tool_error_text(result)


def test_restart_is_a_bodyless_tool_reporting_its_result() -> None:
    # Slice 152: there is no mode left to choose, and the tool posts the bodyless route, reporting
    # its result like the other waited operations. Its only other arguments are the wait pair
    # (slice 216), which rides the query string.
    seen: dict = {}
    context = make_context(_recorder(httpx.Response(202, json=env_json("e-1", "running")), seen))

    result = call_tool(context, "restart_environment", {"env": "e-1"})

    assert result.isError is False
    assert seen["path"] == "/environments/e-1/restart"
    assert not seen["body"]
    assert result.structuredContent["env_id"] == "e-1"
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
    context = make_context(
        _recorder(httpx.Response(200, json=env_json(removedCopies=REMOVED_COPIES)), seen)
    )

    result = call_tool(context, "cleanup_repo", {"env": "e-1"})

    assert result.isError is False
    assert seen["path"] == "/environments/e-1/repos/cleanup"
    assert seen["body"] == b""  # bodyless: there is no per-copy selector to send
    assert result.structuredContent == {"removed_copies": REMOVED_COPIES}


def test_cleanup_repo_with_nothing_to_remove_reports_an_empty_list() -> None:
    context = make_context(lambda request: httpx.Response(200, json=env_json(removedCopies=[])))

    result = call_tool(context, "cleanup_repo", {"env": "e-1"})

    assert result.structuredContent == {"removed_copies": []}


def _cleanup_conflict(removed: list, left: list) -> httpx.Response:
    return httpx.Response(
        409,
        json={
            "type": "conflict",
            "title": "some leftover repository copies could not be removed",
            "status": 409,
            "detail": f"{len(removed)} of {len(removed) + len(left)} leftover repository copies "
            f"removed; {len(left)} left in place",
            "removedCopies": removed,
            "leftInPlaceCopies": left,
        },
        headers={"content-type": "application/problem+json"},
    )


def test_cleanup_repo_partial_refusal_names_both_sides() -> None:
    # The refusal does not roll back, so the tool error has to say what is already gone as well as
    # what stayed — ①'s two extension members, not only its count prose.
    context = make_context(lambda request: _cleanup_conflict(REMOVED_COPIES, LEFT_COPIES))

    text = tool_error_text(call_tool(context, "cleanup_repo", {"env": "e-1"}))

    assert "conflict" in text
    assert "1 of 2 leftover repository copies removed" in text
    assert "Removed: netide-thing (orphaned copy of netide/Thing)." in text
    assert "Left in place: App-escape (shadowed copy of pvginkel/App)." in text


def test_cleanup_repo_refusal_that_removed_nothing_says_so() -> None:
    context = make_context(lambda request: _cleanup_conflict([], LEFT_COPIES))

    text = tool_error_text(call_tool(context, "cleanup_repo", {"env": "e-1"}))

    assert "Removed: none." in text
    assert "Left in place: App-escape (shadowed copy of pvginkel/App)." in text


def test_cleanup_repo_other_refusals_map_like_every_tool() -> None:
    gone = {"type": "not-found", "title": "environment 'e-1' not found", "status": 404}
    context = make_context(lambda request: httpx.Response(404, json=gone))

    text = tool_error_text(call_tool(context, "cleanup_repo", {"env": "e-1"}))

    assert "not-found" in text
    assert "Left in place" not in text


def test_cleanup_repo_takes_no_selector_arguments() -> None:
    # 103: the retired (kind, location) selector is GONE from the agent-facing schema, not merely
    # ignored by the client — an autonomous caller reads this schema to decide how to call the
    # tool, so a lingering argument would advertise a targeting ability that no longer exists.
    schema = _tool_input_schema(make_context(_recorder(httpx.Response(200), {})), "cleanup_repo")
    assert set(schema["properties"]) == {"env"}
    assert schema["required"] == ["env"]


def test_delete_already_gone_is_the_same_plain_ok() -> None:
    gone = {"type": "not-found", "title": "gone", "status": 404}
    context = make_context(lambda request: httpx.Response(404, json=gone))

    result = call_tool(context, "delete_environment", {"env": "e-1"})

    assert result.isError is False  # 404-on-delete is success
    assert result.structuredContent == {}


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
            env_wait_handler=_recorder(_held("answered"), wait_seen),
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
        env_wait_handler=_recorder(_held("answered"), wait_seen),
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
    context = make_context(lambda request: _held("not-answered", env_json(status="starting")))

    result = call_tool(context, "start_environment", {"env": "e-1", "wait": "settled"})

    assert result.isError is False
    assert result.structuredContent["status"] == "starting"
    assert result.structuredContent["wait_ended"] == "expired"


# The four operations that report how their wait ended (D265).
OPERATION_TOOLS = [(tool, args) for tool, args, _m, _p in WAIT_TOOLS if tool != "get_environment"]

# (wait, ①'s KubeCoder-Wait, status, wait_ended). The adapter maps the header and judges nothing:
# the two not-answered snapshots reading `running` and `stopped` are a restart's pre-bring-up and
# stop→start moments, which only the header tells apart from a reached level or a failure.
WAIT_ENDINGS = [
    ("ready", "answered", "running", "reached-ready"),
    ("settled", "answered", "running", "reached-settled"),
    ("settled", "answered", "error", "failed"),
    ("ready", "answered", "stopped", "failed"),
    ("settled", "answered", "deleting", "failed"),
    ("settled", "not-answered", "running", "expired"),
    ("ready", "not-answered", "stopped", "expired"),
    ("settled", "not-answered", "starting", "expired"),
]


def test_wait_ended_is_the_controllers_answer_mapped() -> None:
    for tool, args in OPERATION_TOOLS:
        for wait, outcome, status, ended in WAIT_ENDINGS:
            case = (tool, wait, outcome, status)
            context = make_context(_recorder(_held(outcome, env_json(status=status)), {}))

            result = call_tool(context, tool, {**args, "wait": wait})

            assert result.isError is False, case
            assert result.structuredContent["wait_ended"] == ended, case
            assert result.structuredContent["status"] == status, case


def test_a_call_without_a_wait_reports_no_wait_whatever_the_status() -> None:
    for tool, args in OPERATION_TOOLS:
        context = make_context(lambda request: httpx.Response(202, json=env_json(status="error")))

        result = call_tool(context, tool, args)

        assert result.structuredContent["wait_ended"] == "no-wait", tool
        assert result.structuredContent["status"] == "error", tool


# A sequence that ran on past two failures (the worker records every step and continues).
SETUP_TWO_FAILED = {
    "overall": "failed",
    "steps": [
        {
            "name": "apt-install",
            "command": "apt-get install -y postgresql-client",
            "status": "failed",
            "outputTail": "E: Unable to locate package postgresql-client",
        },
        {"name": "npm-ci", "command": "npm ci", "status": "succeeded", "outputTail": "added 12"},
        {
            "name": "backend",
            "command": "kc project setup",
            "status": "failed",
            "outputTail": "exit 2",
        },
    ],
}
ISSUES = [
    {"severity": "error", "title": "Image pull failed", "detail": "manifest unknown"},
    {"severity": "warning", "title": "Leftover repository copies", "detail": "2 copies"},
]


def test_a_settled_bring_up_with_failed_steps_carries_their_output() -> None:
    # Setup is advisory — a failed step never turns the env `error` — so the case the failure detail
    # exists for arrives as `reached-settled`. Only failed steps and error issues ride.
    body = env_json(name="My Env", setup=SETUP_TWO_FAILED, issues=ISSUES)
    context = make_context(lambda request: _held("answered", body))

    result = call_tool(context, "start_environment", {"env": "e-1", "wait": "settled"})

    assert result.structuredContent == {
        "env_id": "e-1",
        "name": "My Env",
        "wait_ended": "reached-settled",
        "status": "running",
        "status_reason": None,
        "failed_setup_steps": [
            {"name": "apt-install", "output": "E: Unable to locate package postgresql-client"},
            {"name": "backend", "output": "exit 2"},
        ],
        "error_issues": ["Image pull failed"],
    }


def test_the_failure_detail_rides_without_a_wait_too() -> None:
    body = env_json(status="error", statusReason="ImagePullBackOff", issues=ISSUES)
    context = make_context(lambda request: httpx.Response(202, json=body))

    result = call_tool(context, "reset_environment", {"env": "e-1"})

    assert result.structuredContent["wait_ended"] == "no-wait"
    assert result.structuredContent["status_reason"] == "ImagePullBackOff"
    assert result.structuredContent["error_issues"] == ["Image pull failed"]
    assert result.structuredContent["failed_setup_steps"] == []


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


def test_every_wait_budget_says_to_size_it_for_a_held_turn() -> None:
    # Whether a held call hands the caller's turn back is Claude Code's to decide, and in a
    # sub-agent or a headless session it does not: the budget is where a driver learns that.
    context = make_context(_recorder(httpx.Response(200, json=env_json()), {}))

    for tool, _args, _method, _path in WAIT_TOOLS:
        budget = _tool_input_schema(context, tool)["properties"]["wait_ms"]["description"]
        for phrase in (
            "Size it as though the call holds your turn",
            "moved to the background after two minutes",
            "sub-agent",
            "`CLAUDE_AUTO_BACKGROUND_TASKS`",
        ):
            assert phrase in budget, (tool, phrase)


def test_operation_wait_description_names_every_ending() -> None:
    # A driver learns what `wait_ended` can read from the argument that produces it.
    context = make_context(_recorder(httpx.Response(200, json=env_json()), {}))

    for tool, _args in OPERATION_TOOLS:
        description = _tool_input_schema(context, tool)["properties"]["wait"]["description"]
        for phrase in (
            "BLOCKS",
            "wait_ended",
            "reached-ready",
            "reached-settled",
            "`failed`",
            "`expired`",
            "not a failure",
            "no-wait",
            "failed_setup_steps",
        ):
            assert phrase in description, (tool, phrase)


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


# --- the image-drift opt-in (KC-225) ---------------------------------------------------------

DRIFT_BLOB = {
    "stale": [{"kind": "container", "name": "python", "image": "registry:5000/tool:latest"}],
    "unchecked": [{"kind": "image-volume", "name": "home-local", "image": "registry:5000/l:1"}],
}


def _drift_router(paths: list[str], drift: httpx.Response | None = None) -> object:
    """① as the two reads see it: the env at `/environments/{id}`, the drift at its sub-route."""

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/image-drift"):
            return drift or httpx.Response(200, json=DRIFT_BLOB)
        return httpx.Response(200, json=env_json())

    return handler


def test_get_environment_asks_no_drift_by_default() -> None:
    # The registry costs up to the bring-up's 5s budget per call, so the default get never asks ①
    # for it: one read, and a null `imageDrift` the declared schema says is always there.
    paths: list[str] = []
    context = make_context(_drift_router(paths))

    result = call_tool(context, "get_environment", {"env": "e-1"})

    assert result.isError is False
    assert paths == ["/environments/e-1"]
    assert result.structuredContent["imageDrift"] is None
    assert result.structuredContent["envId"] == "e-1"
    schema = _tool_output_schema(context, "get_environment")
    assert "imageDrift" in schema["required"]
    assert schema["$defs"]["ImageDrift"]["properties"].keys() == {"stale", "unchecked"}


def test_get_environment_carries_the_drift_when_asked() -> None:
    # ①'s answer verbatim beside the environment, read after it.
    paths: list[str] = []
    context = make_context(_drift_router(paths))

    result = call_tool(context, "get_environment", {"env": "e-1", "include_image_drift": True})

    assert result.isError is False
    assert paths == ["/environments/e-1", "/environments/e-1/image-drift"]
    assert result.structuredContent["imageDrift"] == DRIFT_BLOB
    assert result.structuredContent["envId"] == "e-1"


def test_the_drift_after_a_wait_rides_the_default_client() -> None:
    # The drift read never waits, so it rides the 15s client even when the env read held a wait on
    # the long one — and it comes after the wait, so it reads the pod the wait reached.
    default_paths: list[str] = []
    wait_paths: list[str] = []

    def held(request: httpx.Request) -> httpx.Response:
        wait_paths.append(request.url.path)
        return _held("answered")

    context = make_context(_drift_router(default_paths), env_wait_handler=held)

    result = call_tool(
        context,
        "get_environment",
        {"env": "e-1", "wait": "settled", "include_image_drift": True},
    )

    assert result.isError is False
    assert wait_paths == ["/environments/e-1"]
    assert default_paths == ["/environments/e-1/image-drift"]
    assert result.structuredContent["imageDrift"] == DRIFT_BLOB


def test_a_refused_drift_read_is_the_tool_error() -> None:
    # ①'s refusal of the second read surfaces as the tool's own, as the first read's would.
    problem = httpx.Response(
        503,
        json={"type": "environment-unreadable", "title": "Environment unreadable", "status": 503},
        headers={"content-type": "application/problem+json"},
    )
    context = make_context(_drift_router([], drift=problem))

    result = call_tool(context, "get_environment", {"env": "e-1", "include_image_drift": True})

    assert "environment-unreadable" in tool_error_text(result)


def test_get_environment_keeps_the_setup_blanking_beside_the_drift() -> None:
    # The two opt-ins are independent: the drift does not bring the setup tails with it.
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/image-drift"):
            return httpx.Response(200, json=DRIFT_BLOB)
        return httpx.Response(200, json=env_json(setup=SETUP_BLOB))

    context = make_context(handler)

    result = call_tool(context, "get_environment", {"env": "e-1", "include_image_drift": True})

    tails = [step["outputTail"] for step in result.structuredContent["setup"]["steps"]]
    assert tails == ["", ""]
    assert result.structuredContent["imageDrift"] == DRIFT_BLOB


def test_only_get_environment_offers_the_image_drift_opt_in() -> None:
    context = make_context(_recorder(httpx.Response(200, json=env_json()), {}))

    for tool in EXPECTED_ENV_TOOLS:
        properties = _tool_input_schema(context, tool)["properties"]
        assert ("include_image_drift" in properties) is (tool == "get_environment"), tool

    flag = _tool_input_schema(context, "get_environment")["properties"]["include_image_drift"]
    assert flag["default"] is False
    assert "registry" in flag["description"]


def test_list_environments_rows_are_headlines() -> None:
    # The fleet list is the reply a long pass makes most often: each row is the headline and
    # nothing else — no pod, logs link, step list, output or issue detail, all `get_environment`'s.
    # The envelope's second class survives the shaping.
    full = env_json(
        "e-1",
        name="My Env",
        statusReason="waiting for pod",
        setup=SETUP_BLOB,
        issues=ISSUES,
        pod={"phase": "Running", "ready": True},
        logsUrl="https://logs.home/e-1",
        lastEnvActivity="2026-10-08T21:14:03Z",
        managedBy="pilot",
    )
    response = httpx.Response(
        200, json={"items": [full, env_json("e-2", status="stopped")], "unprojectable": ["e-3"]}
    )
    context = make_context(_recorder(response, {}))

    result = call_tool(context, "list_environments", {})

    assert result.isError is False
    assert result.structuredContent == {
        "items": [
            {
                "env_id": "e-1",
                "name": "My Env",
                "managed_by": "pilot",
                "repo": "pvginkel/DesignAssistant",
                "status": "running",
                "status_reason": "waiting for pod",
                "setup": {"overall": "failed", "failed_steps": ["apt-install"]},
                "issues": [
                    {"severity": "error", "title": "Image pull failed"},
                    {"severity": "warning", "title": "Leftover repository copies"},
                ],
                "last_env_activity": "2026-10-08T21:14:03Z",
            },
            {
                "env_id": "e-2",
                "name": None,
                "managed_by": None,
                "repo": "pvginkel/DesignAssistant",
                "status": "stopped",
                "status_reason": None,
                "setup": None,
                "issues": [],
                "last_env_activity": None,
            },
        ],
        "unprojectable": ["e-3"],
    }
    # A required field that may be null, so a row without a manager says so (D265, slice 250 R3).
    row_schema = _tool_output_schema(context, "list_environments")["$defs"]["EnvironmentRow"]
    assert "managed_by" in row_schema["required"]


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


def test_get_environment_description_says_a_blank_tail_means_suppressed() -> None:
    # A caller cannot tell "no output" from "output suppressed" by looking at the reply, so the one
    # tool that carries setup steps has to say which call carries the tails and how to ask for them.
    context = make_context(_recorder(httpx.Response(200, json=env_json()), {}))

    get_description = _tool_description(context, "get_environment")
    opt_in = _tool_input_schema(context, "get_environment")["properties"]["include_setup_output"][
        "description"
    ]

    assert "include_setup_output" in get_description
    assert "EMPTY" in get_description
    assert "suppressed" in opt_in


# --- reply shapes (D265) ----------------------------------------------------------------

REMOVED_COPIES = [{"kind": "orphaned", "repo": "netide/Thing", "location": "netide-thing"}]
LEFT_COPIES = [{"kind": "shadowed", "repo": "pvginkel/App", "location": "App-escape"}]

# Each reshaped env tool and what its description must name — the text a model reads is the only
# place it learns the reply's shape before it calls.
_RESULT_FIELDS = ["wait_ended", "failed_setup_steps", "error_issues", "get_environment"]
RESHAPED_DESCRIPTIONS = {
    "list_environments": [
        "env_id",
        "managed_by",
        "`mcp`",
        "status_reason",
        "failed_steps",
        "last_env_activity",
        "get_environment",
    ],
    "create_environment": _RESULT_FIELDS,
    "start_environment": _RESULT_FIELDS,
    "reset_environment": _RESULT_FIELDS,
    "restart_environment": _RESULT_FIELDS,
    "delete_environment": ["`{}`"],
    "stop_environment": ["`{}`"],
    "kill_environment": ["`{}`"],
    "rename_environment": ["old_name", "new_name"],
    "cleanup_repo": ["removed_copies", "left in place"],
}


def test_every_reshaped_description_states_its_reply_shape() -> None:
    descriptions = _tool_descriptions(make_context(_recorder(httpx.Response(200), {})))

    for tool, phrases in RESHAPED_DESCRIPTIONS.items():
        for phrase in phrases:
            assert phrase in descriptions[tool], (tool, phrase)
        for stale in ("updated environment", "returned env", "EMPTY", "output tail"):
            assert stale not in descriptions[tool], (tool, stale)


def test_only_get_environment_declares_the_environment_record() -> None:
    # A clean break: no operation or list keeps an `Environment`-shaped reply, so no output schema
    # but the get's carries the record's fields.
    context = make_context(_recorder(httpx.Response(200, json=env_json()), {}))

    for tool in EXPECTED_ENV_TOOLS:
        schema = json.dumps(_tool_output_schema(context, tool))
        assert ("envId" in schema) is (tool == "get_environment"), tool
        assert ("outputTail" in schema) is (tool == "get_environment"), tool
