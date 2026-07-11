"""Environment MCP tools (CT-05/CT-19/CT-20/CT-21), driven through the real MCP protocol.

Each test drives a tool with a recording ``httpx.MockTransport`` behind the real controller client,
then asserts the ① endpoint the tool hit (method/URL), that the explicit ``env`` was threaded into
the ① path, that the operator bearer was sent, and that a problem+json refusal surfaces as an MCP
tool error (``isError``)."""

from __future__ import annotations

import json

import httpx

from .conftest import call_tool, env_json, list_tool_names, make_context, tool_error_text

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
        "sync_environment",
        "cleanup_repo",
    ]
)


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


def test_create_environment_sends_repo() -> None:
    seen: dict = {}
    context = make_context(_recorder(httpx.Response(202, json=env_json()), seen))

    result = call_tool(context, "create_environment", {"repo": "pvginkel/DesignAssistant"})

    assert result.isError is False
    assert seen["method"] == "POST"
    assert seen["path"] == "/environments"
    assert json.loads(seen["body"]) == {"repo": "pvginkel/DesignAssistant"}


def test_list_environments_returns_items_and_passes_filter() -> None:
    seen: dict = {}
    context = make_context(_recorder(httpx.Response(200, json={"items": [env_json()]}), seen))

    result = call_tool(context, "list_environments", {"status": "running"})

    assert result.isError is False
    assert "status=running" in seen["url"]
    assert len(result.structuredContent["result"]) == 1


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


def test_sync_defaults_to_safe_sync_and_threads_mode() -> None:
    seen: dict = {}
    context = make_context(
        _recorder(
            httpx.Response(
                200,
                json={
                    "mode": "safe-sync",
                    "repos": [],
                    "restartNeeded": [],
                    "restartPerformed": False,
                },
            ),
            seen,
        )
    )

    result = call_tool(context, "sync_environment", {"env": "e-1"})

    assert result.isError is False
    assert seen["path"] == "/environments/e-1/sync"
    assert json.loads(seen["body"]) == {"mode": "safe-sync"}


def test_cleanup_repo_sends_kind_location_body() -> None:
    seen: dict = {}
    context = make_context(
        _recorder(httpx.Response(200, json={**env_json(), "deadWeightCopies": []}), seen)
    )

    result = call_tool(
        context,
        "cleanup_repo",
        {"env": "e-1", "kind": "shadowed", "location": "pvginkel/shared/x"},
    )

    assert result.isError is False
    assert seen["path"] == "/environments/e-1/repos/cleanup"
    assert json.loads(seen["body"]) == {"kind": "shadowed", "location": "pvginkel/shared/x"}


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
            json={"type": "admission-blocked", "title": "Node at capacity", "status": 409,
                  "detail": "5/5 environments running"},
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
