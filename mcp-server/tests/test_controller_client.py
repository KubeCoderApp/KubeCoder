"""Contract tests for the adapter's surface-① client (env methods) against ``httpx.MockTransport``
— pins method, URL, bearer header, request body, and error mapping. Mirrors
``bot/tests/test_controller_client.py``; the adapter carries its own client (it must not import
``kubecoder_bot``)."""

from __future__ import annotations

import asyncio
import json

import httpx

from kubecoder_contracts import (
    CONTENT_SHA256_HEADER,
    ENV_WAIT_OUTCOME_HEADER,
    EnvStatus,
    EnvWait,
    EnvWaitOutcome,
)
from kubecoder_mcp.controller_client import ControllerError

from .conftest import env_json, make_client

PROJECT_LIST_JSON = {
    "projects": [
        {"project": "root", "description": "The repo itself", "cwd": ".", "repo": "pvginkel/App"},
        {"project": "backend", "description": None, "cwd": "backend", "repo": "pvginkel/App"},
    ]
}


def test_create_sends_bearer_and_repo_returns_environment() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = request.content
        return httpx.Response(202, json=env_json())

    reply = asyncio.run(make_client(handler).create_environment("pvginkel/DesignAssistant"))

    assert seen["method"] == "POST"
    assert seen["url"] == "http://controller:8080/environments"
    assert seen["auth"] == "Bearer api-token"
    assert b'"repo":"pvginkel/DesignAssistant"' in seen["body"]
    assert reply.environment.env_id == "e-1"
    assert reply.wait_outcome is None


def test_a_held_operation_carries_the_wait_header_and_an_unheld_one_none() -> None:
    # The four op routes answer a held call with `KubeCoder-Wait`; the client is where the header
    # is read, since the tool layer only ever sees what the client returns.
    for method_name, args in [
        ("create_environment", ("pvginkel/x",)),
        ("start_environment", ("e-1",)),
        ("reset_environment", ("e-1",)),
        ("restart_environment", ("e-1",)),
    ]:
        for outcome in EnvWaitOutcome:

            def handler(_request: httpx.Request, value: str = outcome.value) -> httpx.Response:
                return httpx.Response(
                    200, json=env_json(), headers={ENV_WAIT_OUTCOME_HEADER: value}
                )

            client = make_client(handler)
            reply = asyncio.run(getattr(client, method_name)(*args, EnvWait.settled, 1000))
            assert reply.wait_outcome is outcome, (method_name, outcome)

        unheld = make_client(lambda _request: httpx.Response(202, json=env_json()))
        assert asyncio.run(getattr(unheld, method_name)(*args)).wait_outcome is None, method_name


def test_list_environments_passes_filters_and_parses_the_envelope() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200, json={"items": [env_json("e-1", "running")], "unprojectable": ["e-2"]}
        )

    fleet = asyncio.run(
        make_client(handler).list_environments(status=EnvStatus.running, repo="a/b")
    )
    assert "status=running" in seen["url"]
    assert "repo=a%2Fb" in seen["url"] or "repo=a/b" in seen["url"]
    assert fleet.items[0].status == EnvStatus.running
    assert fleet.unprojectable == ["e-2"]

    asyncio.run(make_client(handler).list_environments(managed_by="pilot"))
    assert seen["url"] == "http://controller:8080/environments?managedBy=pilot"


def test_create_sends_managed_and_name() -> None:  # slice 250
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content
        return httpx.Response(202, json=env_json())

    asyncio.run(make_client(handler).create_environment("a/b", managed=True, name="Pilot 1"))

    assert json.loads(seen["body"]) == {"repo": "a/b", "managed": True, "name": "Pilot 1"}


def _check_lifecycle_post(method_name: str, expected_path: str, status: str) -> object:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(202, json=env_json("e-1", status))

    result = asyncio.run(getattr(make_client(handler), method_name)("e-1"))
    assert seen["method"] == "POST"
    assert seen["url"] == f"http://controller:8080{expected_path}"
    assert seen["auth"] == "Bearer api-token"
    return result


def test_get_stop_kill_start_reset_hit_expected_paths() -> None:
    assert _check_lifecycle_post("stop_environment", "/environments/e-1/stop", "stopping").env_id
    assert _check_lifecycle_post("kill_environment", "/environments/e-1/kill", "stopping").env_id
    started = _check_lifecycle_post("start_environment", "/environments/e-1/start", "starting")
    assert started.environment.env_id == "e-1"
    reset = _check_lifecycle_post("reset_environment", "/environments/e-1/reset", "starting")
    assert reset.environment.env_id == "e-1"


def test_get_environment_gets_path() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        return httpx.Response(200, json=env_json())

    asyncio.run(make_client(handler).get_environment("e-1"))
    assert seen["method"] == "GET"
    assert seen["url"] == "http://controller:8080/environments/e-1"


def test_get_image_drift_gets_the_sub_route_and_parses_both_lists() -> None:  # KC-225
    seen: dict = {}
    row = {"kind": "container", "name": "python", "image": "registry:5000/tool:latest"}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"stale": [row], "unchecked": []})

    drift = asyncio.run(make_client(handler).get_image_drift("e-1"))
    assert seen["method"] == "GET"
    assert seen["url"] == "http://controller:8080/environments/e-1/image-drift"
    assert [(image.kind, image.name, image.image) for image in drift.stale] == [
        ("container", "python", "registry:5000/tool:latest")
    ]
    assert drift.unchecked == []


def test_rename_sends_body_returns_env() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=env_json("e-1", "running", name="My Env"))

    env = asyncio.run(make_client(handler).rename_environment("e-1", "My Env"))
    assert seen["url"] == "http://controller:8080/environments/e-1/rename"
    assert seen["body"] == {"name": "My Env"}
    assert env.name == "My Env"


def test_rename_conflict_raises_controller_error() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={"type": "name-conflict", "title": "Name already in use", "status": 409},
            headers={"content-type": "application/problem+json"},
        )

    try:
        asyncio.run(make_client(handler).rename_environment("e-1", "Taken"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 409
        assert exc.problem.type == "name-conflict"


def test_delete_404_is_success_returns_none() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"type": "not-found", "title": "gone", "status": 404})

    assert asyncio.run(make_client(handler).delete_environment("e-1")) is None


def test_delete_other_error_raises() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"type": "conflict", "title": "busy", "status": 409})

    try:
        asyncio.run(make_client(handler).delete_environment("e-1"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 409


def test_restart_posts_the_bodyless_route_and_parses_the_environment() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = request.content
        return httpx.Response(202, json=env_json("e-1", "running"))

    result = asyncio.run(make_client(handler).restart_environment("e-1"))
    assert seen["url"] == "http://controller:8080/environments/e-1/restart"
    assert not seen["body"]
    assert result.environment.env_id == "e-1"


def test_restart_refusal_carries_the_composition_error_to_the_caller() -> None:
    # R9/R12 at the north surface: the whole value of validate-before-stop is that the refusal
    # names the fault, so the 422 must reach the tool layer as a ControllerError carrying the
    # problem's title AND detail — never be flattened into a bare status.
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "type": "validation-error",
                "status": 422,
                "title": ".kubecoder/config.yaml is invalid",
                "detail": "ports.0.port: input should be a valid integer",
            },
            headers={"content-type": "application/problem+json"},
        )

    try:
        asyncio.run(make_client(handler).restart_environment("e-1"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 422
        assert exc.problem.title == ".kubecoder/config.yaml is invalid"
        assert "ports.0.port" in exc.problem.detail


def test_cleanup_repo_posts_route_with_no_body_returns_env() -> None:
    # 103: the client follows the endpoint to the BODYLESS bulk form. There is no per-copy
    # selector left to send, so the request carries no body at all (the idiom the other lifecycle
    # POSTs on this client already use), and the response is read back through the issue channel.
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["content"] = request.content
        removed = [{"kind": "orphaned", "repo": "netide/Thing", "location": "netide-thing"}]
        return httpx.Response(200, json=env_json("e-1", "running", removedCopies=removed))

    env = asyncio.run(make_client(handler).cleanup_repo("e-1"))
    assert seen["url"] == "http://controller:8080/environments/e-1/repos/cleanup"
    assert seen["content"] == b""  # no selector body, not an empty JSON object
    assert env.cleanup_pending is False
    assert env.issues == []
    assert [c.location for c in env.removed_copies] == ["netide-thing"]


def test_list_projects_gets_env_path_and_parses_rows() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=PROJECT_LIST_JSON)

    response = asyncio.run(make_client(handler).list_projects("e-1"))
    assert seen["method"] == "GET"
    assert seen["url"] == "http://controller:8080/environments/e-1/projects"
    assert seen["auth"] == "Bearer api-token"
    assert [v.project for v in response.projects] == ["root", "backend"]
    assert response.projects[0].cwd == "."


def test_run_project_command_posts_verb_path_and_body() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"ok": True, "exitCode": 0, "output": "build ok", "nothingRan": False}
        )

    result = asyncio.run(make_client(handler).run_project_command("e-1", "build", "backend"))
    assert seen["method"] == "POST"
    assert seen["url"] == "http://controller:8080/environments/e-1/projects/build"
    assert seen["auth"] == "Bearer api-token"
    assert seen["body"] == {"project": "backend"}
    assert result.ok is True
    assert result.exit_code == 0


def test_run_project_command_omits_body_when_no_project() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content
        return httpx.Response(
            200, json={"ok": True, "exitCode": 0, "output": "all ok", "nothingRan": False}
        )

    asyncio.run(make_client(handler).run_project_command("e-1", "test", None))
    assert seen["body"] == b""  # body-less POST ⇒ all components


def test_run_project_command_failure_is_result_not_error() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"ok": False, "exitCode": 1, "output": "tests failed", "nothingRan": False}
        )

    result = asyncio.run(make_client(handler).run_project_command("e-1", "test", None))
    assert result.ok is False  # a RUN-but-FAILED command is a normal 200 result
    assert result.exit_code == 1
    assert result.output == "tests failed"


def test_run_project_command_env_not_running_raises() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={"type": "env-not-running", "title": "Environment not running", "status": 409},
            headers={"content-type": "application/problem+json"},
        )

    try:
        asyncio.run(make_client(handler).run_project_command("e-1", "build", None))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 409
        assert exc.problem.type == "env-not-running"


def _recording(response: httpx.Response, seen: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return response

    return handler


def test_read_file_gets_the_path_and_returns_bytes_and_their_hash() -> None:
    seen: list[httpx.Request] = []
    response = httpx.Response(
        200,
        content=b"\x00\x01raw",
        headers={"content-type": "application/octet-stream", CONTENT_SHA256_HEADER: "ab" * 32},
    )

    read = asyncio.run(make_client(_recording(response, seen)).read_file("e-1", "/work/a b.bin"))

    [request] = seen
    assert request.method == "GET"
    assert request.url.path == "/environments/e-1/file"
    assert dict(request.url.params) == {"path": "/work/a b.bin"}
    assert request.headers["authorization"] == "Bearer api-token"
    assert (read.content, read.sha256) == (b"\x00\x01raw", "ab" * 32)


def test_write_file_puts_the_raw_body_and_returns_the_written_hash() -> None:
    seen: list[httpx.Request] = []
    response = httpx.Response(204, headers={CONTENT_SHA256_HEADER: "cd" * 32})
    client = make_client(_recording(response, seen))

    unguarded = asyncio.run(client.write_file("e-1", "/work/a", b"new\n", None))
    guarded = asyncio.run(client.write_file("e-1", "/work/a", b"", "ef" * 32))

    assert (unguarded, guarded) == ("cd" * 32, "cd" * 32)
    assert [request.method for request in seen] == ["PUT", "PUT"]
    assert {request.url.path for request in seen} == {"/environments/e-1/file"}
    assert dict(seen[0].url.params) == {"path": "/work/a"}
    assert seen[0].content == b"new\n"
    assert dict(seen[1].url.params) == {"path": "/work/a", "expectedSha256": "ef" * 32}
    assert seen[1].content == b""
    assert seen[0].headers["authorization"] == "Bearer api-token"


def test_delete_file_deletes_the_path_and_a_404_raises() -> None:
    seen: list[httpx.Request] = []
    asyncio.run(make_client(_recording(httpx.Response(204), seen)).delete_file("e-1", "/work/old"))

    [request] = seen
    assert request.method == "DELETE"
    assert request.url.path == "/environments/e-1/file"
    assert dict(request.url.params) == {"path": "/work/old"}

    missing = httpx.Response(
        404,
        json={"type": "not-found", "title": "Not found", "status": 404},
        headers={"content-type": "application/problem+json"},
    )
    try:
        asyncio.run(make_client(lambda _request: missing).delete_file("e-1", "/work/gone"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert (exc.status, exc.problem.type) == (404, "not-found")


def test_list_files_gets_the_page_and_parses_the_listing() -> None:
    seen: list[httpx.Request] = []
    body = {
        "files": [{"path": "/work/a/", "isDirectory": True}],
        "totalCount": 3,
        "limitHit": True,
    }
    client = make_client(_recording(httpx.Response(200, json=body), seen))

    listing = asyncio.run(client.list_files("e-1", "/work", 2, 1))

    [request] = seen
    assert request.method == "GET"
    assert request.url.path == "/environments/e-1/files"
    assert dict(request.url.params) == {"path": "/work", "offset": "2", "limit": "1"}
    assert [(entry.path, entry.is_directory) for entry in listing.files] == [("/work/a/", True)]
    assert (listing.total_count, listing.limit_hit) == (3, True)


def test_find_files_gets_the_pattern_and_parses_the_result() -> None:
    seen: list[httpx.Request] = []
    body = {
        "pattern": "**/*.md",
        "files": ["/work/a.md"],
        "totalCount": 1,
        "limitHit": False,
        "skipped": 2,
        "truncated": True,
    }
    client = make_client(_recording(httpx.Response(200, json=body), seen))

    found = asyncio.run(client.find_files("e-1", "**/*.md", 0, 50))

    [request] = seen
    assert request.method == "GET"
    assert request.url.path == "/environments/e-1/files/find"
    assert dict(request.url.params) == {"pattern": "**/*.md", "offset": "0", "limit": "50"}
    assert found.files == ["/work/a.md"]
    assert (found.skipped, found.truncated) == (2, True)


def test_problem_json_maps_to_controller_error() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "type": "admission-blocked",
                "title": "Node at capacity",
                "status": 409,
                "runningEnvironments": 6,
                "maxEnvironments": 5,
                "overflowEnvironments": 1,
                "overflowSlots": 2,
                "exemptEnvironments": 3,
            },
            headers={"content-type": "application/problem+json"},
        )

    try:
        asyncio.run(make_client(handler).create_environment("pvginkel/x"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 409
        assert exc.problem.type == "admission-blocked"
        extra = exc.problem.model_extra or {}
        assert {
            k: extra[k]
            for k in (
                "maxEnvironments",
                "overflowEnvironments",
                "overflowSlots",
                "exemptEnvironments",
            )
        } == {
            "maxEnvironments": 5,
            "overflowEnvironments": 1,
            "overflowSlots": 2,
            "exemptEnvironments": 3,
        }


def test_non_problem_error_body_synthesises_problem() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    try:
        asyncio.run(make_client(handler).get_environment("e-1"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 502
        assert exc.problem.type == "internal"


def test_connect_error_wraps_into_controller_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    try:
        asyncio.run(make_client(handler).list_environments())
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 503
        assert exc.problem.type == "controller-unreachable"


def test_read_timeout_wraps_into_controller_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    try:
        asyncio.run(make_client(handler).get_environment("e-1"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 503
        assert exc.problem.type == "controller-unreachable"
