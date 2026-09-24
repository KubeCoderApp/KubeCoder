"""Project MCP tools (CT-06/CT-07/CT-19/CT-20/CT-21), driven through the real MCP protocol.

Asserts the ① endpoint each tool hits (method/URL/verb-path/body), that the explicit ``env`` is
threaded into the ① path and the operator bearer is sent, that ``list_projects`` returns the
``{project, description, cwd}`` rows (``repo`` dropped unless names collide), that a run-but-failed
command is a **normal** result (``ok=false``, not a tool error) while an infra refusal is a tool
error, and — the load-bearing wiring — that the four run verbs ride the **dedicated long-read**
controller client while the fast ``list_projects`` GET stays on the default 15s one."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from kubecoder_mcp.context import build_context
from kubecoder_mcp.controller_client import CONTROLLER_TIMEOUT_SECONDS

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

EXPECTED_PROJECT_TOOLS = sorted(
    ["list_projects", "build_project", "test_project", "lint_project", "setup_project"]
)

PROJECT_LIST_JSON = {
    "projects": [
        {"project": "root", "description": "The repo itself", "cwd": ".", "repo": "pvginkel/App"},
        {"project": "backend", "description": None, "cwd": "backend", "repo": "pvginkel/App"},
    ]
}

# Two same-named `root` components across the env's two repos — the collision `repo` disambiguates.
COLLIDING_LIST_JSON = {
    "projects": [
        {"project": "root", "description": "App root", "cwd": ".", "repo": "pvginkel/App"},
        {"project": "root", "description": "Lib root", "cwd": ".", "repo": "pvginkel/Lib"},
    ]
}

OK_RESULT = {"ok": True, "exitCode": 0, "output": "build ok", "nothingRan": False}


def _recorder(response: httpx.Response, seen: dict) -> object:
    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = request.content
        return response

    return handler


def test_registers_env_and_project_tools() -> None:  # CT-05/06/07
    context = make_context(lambda request: httpx.Response(200, json=env_json()))
    names = set(list_tool_names(context))
    assert set(EXPECTED_ENV_TOOLS).issubset(names)
    assert set(EXPECTED_PROJECT_TOOLS).issubset(names)


def test_list_projects_rides_default_client_and_drops_repo() -> None:  # CT-06 / CT-20 / CT-21
    default_seen: dict = {}
    project_seen: dict = {}
    context = make_context(
        _recorder(httpx.Response(200, json=PROJECT_LIST_JSON), default_seen),
        project_handler=_recorder(httpx.Response(200, json=OK_RESULT), project_seen),
    )

    result = call_tool(context, "list_projects", {"env": "e-1"})

    assert result.isError is False
    assert default_seen["method"] == "GET"
    assert default_seen["path"] == "/environments/e-1/projects"
    assert default_seen["auth"] == "Bearer api-token"
    assert project_seen == {}  # the fast GET did NOT ride the long-read run-verb client
    rows = result.structuredContent["result"]
    assert rows[0] == {"project": "root", "description": "The repo itself", "cwd": "."}
    assert all("repo" not in row for row in rows)  # dropped — no same-named collision


def test_list_projects_keeps_repo_on_name_collision() -> None:
    context = make_context(lambda request: httpx.Response(200, json=COLLIDING_LIST_JSON))

    result = call_tool(context, "list_projects", {"env": "e-1"})

    rows = result.structuredContent["result"]
    assert [row["repo"] for row in rows] == ["pvginkel/App", "pvginkel/Lib"]


def test_run_verbs_ride_long_client_with_verb_path() -> None:  # the load-bearing wiring
    for tool, verb in [
        ("build_project", "build"),
        ("test_project", "test"),
        ("lint_project", "lint"),
        ("setup_project", "setup"),
    ]:
        default_seen: dict = {}
        project_seen: dict = {}
        context = make_context(
            _recorder(httpx.Response(200, json=env_json()), default_seen),
            project_handler=_recorder(httpx.Response(200, json=OK_RESULT), project_seen),
        )

        result = call_tool(context, tool, {"env": "e-1", "project": "backend"})

        assert result.isError is False, tool
        assert project_seen["method"] == "POST", tool
        assert project_seen["path"] == f"/environments/e-1/projects/{verb}", tool
        assert project_seen["auth"] == "Bearer api-token", tool
        assert json.loads(project_seen["body"]) == {"project": "backend"}, tool
        assert default_seen == {}, tool  # a run verb NEVER rides the default 15s client
        assert result.structuredContent["ok"] is True, tool


def test_run_verb_absent_project_sends_no_body() -> None:  # absent ⇒ all components
    project_seen: dict = {}
    context = make_context(
        lambda request: httpx.Response(200, json=env_json()),
        project_handler=_recorder(httpx.Response(200, json=OK_RESULT), project_seen),
    )

    result = call_tool(context, "build_project", {"env": "e-1"})

    assert result.isError is False
    assert project_seen["path"] == "/environments/e-1/projects/build"
    assert project_seen["body"] == b""


def test_failing_command_is_normal_result_not_tool_error() -> None:  # CT-07
    failed = {"ok": False, "exitCode": 1, "output": "2 tests failed", "nothingRan": False}
    context = make_context(
        lambda request: httpx.Response(200, json=env_json()),
        project_handler=lambda request: httpx.Response(200, json=failed),
    )

    result = call_tool(context, "test_project", {"env": "e-1", "project": "backend"})

    assert result.isError is False  # a run-but-failed command is a normal tool result
    assert result.structuredContent["ok"] is False
    assert result.structuredContent["exitCode"] == 1
    assert result.structuredContent["output"] == "2 tests failed"


@pytest.mark.parametrize("tool", ["build_project", "test_project", "lint_project"])
def test_nothing_ran_is_normal_result_with_field_intact(tool: str) -> None:  # R1
    skipped = {
        "ok": False,
        "exitCode": 3,
        "output": "root: no statements — skipped",
        "nothingRan": True,
    }
    context = make_context(
        lambda request: httpx.Response(200, json=env_json()),
        project_handler=lambda request: httpx.Response(200, json=skipped),
    )

    result = call_tool(context, tool, {"env": "e-1", "project": "root"})

    assert result.isError is False  # nothing ran is a normal tool result, never a tool error
    assert result.structuredContent == skipped


def test_run_verb_descriptions_explain_nothing_ran() -> None:
    context = make_context(lambda request: httpx.Response(200, json=env_json()))

    async def _run() -> dict[str, str]:
        async with mcp_session(context) as session:
            tools = await session.list_tools()
            return {t.name: " ".join((t.description or "").split()) for t in tools.tools}

    descriptions = asyncio.run(_run())

    for tool in ("build_project", "test_project", "lint_project"):
        assert "`nothingRan=true`" in descriptions[tool], tool
        assert "neither a pass nor a failure" in descriptions[tool], tool
    assert "nothingRan" not in descriptions["setup_project"]  # setup never reports nothing ran


def test_env_not_running_becomes_tool_error() -> None:  # ① 409 → MCP tool error
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "type": "env-not-running",
                "title": "Environment not running",
                "status": 409,
                "detail": "e-1 is stopped",
            },
            headers={"content-type": "application/problem+json"},
        )

    context = make_context(
        lambda request: httpx.Response(200, json=env_json()), project_handler=handler
    )

    result = call_tool(context, "build_project", {"env": "e-1"})

    text = tool_error_text(result)
    assert "env-not-running" in text
    assert "e-1 is stopped" in text


def test_list_projects_env_is_required() -> None:  # CT-20 — no implicit "current env"
    context = make_context(lambda request: httpx.Response(200, json=PROJECT_LIST_JSON))
    result = call_tool(context, "list_projects", {})
    assert result.isError is True


def test_build_context_gives_run_verbs_a_long_read_client() -> None:
    """The four run verbs ride a dedicated controller client whose read timeout clears the
    controller's 600s ceiling — a real build must not abort at the default 15s as a spurious 503."""
    context = build_context(make_settings())
    try:
        assert context.controller._client.timeout.read == CONTROLLER_TIMEOUT_SECONDS
        assert context.project_controller._client.timeout.read >= 600
        assert context.controller._client is not context.project_controller._client
        assert set(context.http_clients) == {
            context.controller._client,
            context.project_controller._client,
            context.sessions_stream_controller._client,
            context.env_wait_controller._client,
        }
    finally:
        asyncio.run(context.aclose())
