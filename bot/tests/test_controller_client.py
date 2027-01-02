from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest

from kubecoder_bot.controller_client import ControllerClient, ControllerError
from kubecoder_contracts import ClientSource, EnvStatus


def _client(handler) -> ControllerClient:
    transport = httpx.MockTransport(handler)
    return ControllerClient(
        httpx.AsyncClient(transport=transport), "http://controller:8080", "api-token"
    )


def _env_json(env_id: str = "e-1", status: str = "provisioning") -> dict:
    return {
        "envId": env_id,
        "repo": "pvginkel/DesignAssistant",
        "repos": [
            {
                "url": "https://github.com/pvginkel/DesignAssistant.git",
                "dir": "/work/DesignAssistant",
                "shared": False,
                "ref": None,
            }
        ],
        "profile": "claude-dev",
        "status": status,
        "mode": "normal",
        "capabilities": {
            "capacityExempt": {"enabled": False},
            "codeTunnel": {"enabled": True, "state": "inactive"},
            "editor": {
                "state": "none",
                "address": None,
                "basePath": f"/code/{env_id}",
                "opens": None,
            },
            "fleetAdmin": {"enabled": False},
            "github": {"level": "rw"},
            "samba": {"enabled": True},
            "sshd": {"enabled": False, "state": "disabled"},
        },
        "endpoints": {"host": f"{env_id}.home", "dnsName": f"{env_id}.home"},
        "setupRunning": False,
        "memoryLimit": "8Gi",
        "storage": {"envFolder": f"/zfs/{env_id}"},
        "createdAt": "2026-06-16T18:24:55Z",
        "updatedAt": "2026-06-16T18:25:40Z",
        "lastEnvActivity": None,
        "managedBy": None,
    }


def test_create_sends_bearer_and_repo_returns_environment() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = request.content
        return httpx.Response(202, json=_env_json())

    env = asyncio.run(_client(handler).create_environment("pvginkel/DesignAssistant"))

    assert seen["method"] == "POST"
    assert seen["url"] == "http://controller:8080/environments"
    assert seen["auth"] == "Bearer api-token"
    assert b'"repo":"pvginkel/DesignAssistant"' in seen["body"]
    assert env.env_id == "e-1"
    assert env.status == EnvStatus.provisioning


def test_problem_json_maps_to_controller_error() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "type": "admission-blocked",
                "title": "Node at capacity",
                "status": 409,
                "node": "srvk8s4",
                "runningEnvironments": 5,
                "overflowEnvironments": 0,
                "exemptEnvironments": 0,
                "overflowSlots": 0,
                "maxEnvironments": 5,
            },
            headers={"content-type": "application/problem+json"},
        )

    try:
        asyncio.run(_client(handler).create_environment("pvginkel/x"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 409
        assert exc.problem.type == "admission-blocked"
        assert (exc.problem.model_extra or {})["maxEnvironments"] == 5


def test_non_problem_error_body_synthesises_problem() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    try:
        asyncio.run(_client(handler).capacity())
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 502
        assert exc.problem.type == "internal"


def test_connect_error_wraps_into_controller_error() -> None:  # R1 — controller unreachable
    # A transport failure (controller down / refused) never produced an HTTP status; the client
    # must still surface it as a ControllerError so handlers render the refusal inline, not a
    # bare httpx traceback.
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    try:
        asyncio.run(_client(handler).list_environments())
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 503
        assert exc.problem.type == "controller-unreachable"
        assert exc.problem.title  # a renderable title for refusal()


def test_read_timeout_wraps_into_controller_error() -> None:  # R1 — controller timed out
    # A read-timeout on the 15s client timeout is the other transport family; it wraps identically.
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    try:
        asyncio.run(_client(handler).capacity())
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 503
        assert exc.problem.type == "controller-unreachable"


def test_delete_404_is_success_returns_none() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"type": "not-found", "title": "gone", "status": 404})

    assert asyncio.run(_client(handler).delete_environment("e-1")) is None


def test_delete_other_error_raises() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"type": "conflict", "title": "busy", "status": 409})

    try:
        asyncio.run(_client(handler).delete_environment("e-1"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 409


def test_reset_posts_reset_path_and_returns_environment() -> None:  # BT-03
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(202, json=_env_json("e-1", status="starting"))

    env = asyncio.run(_client(handler).reset_environment("e-1"))

    assert seen["method"] == "POST"
    assert seen["url"] == "http://controller:8080/environments/e-1/reset"
    assert seen["auth"] == "Bearer api-token"
    assert env.env_id == "e-1"
    assert env.status == EnvStatus.starting


def test_kill_posts_kill_path_and_returns_environment() -> None:  # BT-04
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        # Both 200 (idempotent no-op) and 202 (force-deleted) carry an Environment body; 202 here.
        return httpx.Response(202, json=_env_json("e-1", status="stopping"))

    env = asyncio.run(_client(handler).kill_environment("e-1"))

    assert seen["method"] == "POST"
    assert seen["url"] == "http://controller:8080/environments/e-1/kill"
    assert seen["auth"] == "Bearer api-token"
    assert env.env_id == "e-1"
    assert env.status == EnvStatus.stopping


def test_rename_sends_bearer_route_body_returns_env() -> None:  # TS-04-01 / BT-06
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_env_json("e-1", status="running"))

    env = asyncio.run(_client(handler).rename_environment("e-1", "My Env"))

    assert seen["method"] == "POST"
    assert seen["url"] == "http://controller:8080/environments/e-1/rename"
    assert seen["auth"] == "Bearer api-token"
    assert seen["body"] == {"name": "My Env"}
    assert env.env_id == "e-1"
    assert env.status == EnvStatus.running


def test_rename_clear_sends_empty_name_verbatim() -> None:  # TS-04-02
    # The empty-string clear is sent as-is — the controller trims and treats whitespace-only as a
    # clear; the bot does not special-case it.
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_env_json("e-1", status="running"))

    asyncio.run(_client(handler).rename_environment("e-1", ""))
    assert seen["body"] == {"name": ""}


def test_rename_name_conflict_raises_controller_error() -> None:  # TS-04-03
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "type": "name-conflict",
                "title": "Name already in use",
                "status": 409,
                "detail": "another environment already uses that name",
            },
            headers={"content-type": "application/problem+json"},
        )

    try:
        asyncio.run(_client(handler).rename_environment("e-1", "Taken"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 409
        assert exc.problem.type == "name-conflict"


def test_cleanup_repo_posts_route_with_no_body_returns_env() -> None:  # EP-01 / D165
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["content"] = request.content
        # the updated snapshot no longer reports the cleaned copies, so nothing is pending; beside
        # it, the copies this call removed
        body = {
            **_env_json("e-1", status="running"),
            "issues": [],
            "cleanupPending": False,
            "removedCopies": [{"kind": "shadowed", "repo": "netide/Thing", "location": "libs/t"}],
        }
        return httpx.Response(200, json=body)

    env = asyncio.run(_client(handler).cleanup_repo("e-1"))

    assert seen["method"] == "POST"
    assert seen["url"] == "http://controller:8080/environments/e-1/repos/cleanup"
    assert seen["auth"] == "Bearer api-token"
    # The action is env-level and BODYLESS — there is nothing to select, so nothing is sent (the
    # bodyless idiom of the other POST lifecycle ops). Asserted on the raw bytes: a `{}` body would
    # be accepted by the controller and would sail past a json.loads-based check.
    assert seen["content"] == b""
    assert env.env_id == "e-1"
    assert env.issues == []
    assert env.cleanup_pending is False
    assert [c.location for c in env.removed_copies] == ["libs/t"]


def test_cleanup_repo_409_undeletable_location_raises() -> None:  # EP-01 (per-copy refusal)
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={"type": "conflict", "title": "Some copies were left in place", "status": 409},
            headers={"content-type": "application/problem+json"},
        )

    try:
        asyncio.run(_client(handler).cleanup_repo("e-1"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 409
        assert exc.problem.type == "conflict"


def test_list_environments_passes_filters_and_parses_the_envelope() -> None:
    # Both halves of the fleet envelope reach the caller: the projected items, and the env-ids the
    # controller could not project — which the seed's departure diff subtracts.
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={"items": [_env_json("e-1", "running")], "unprojectable": ["e-2"]},
        )

    fleet = asyncio.run(_client(handler).list_environments(status=EnvStatus.running))
    assert seen["url"].endswith("/environments?status=running")
    assert fleet.items[0].status == EnvStatus.running
    assert fleet.unprojectable == ["e-2"]


def test_list_environments_reads_an_envelope_without_the_second_class() -> None:
    # ``unprojectable`` defaults to empty, so a fleet that projected whole carries no set.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": [_env_json("e-1", "running")]})

    fleet = asyncio.run(_client(handler).list_environments())
    assert [e.env_id for e in fleet.items] == ["e-1"]
    assert fleet.unprojectable == []


def test_search_repos_query_and_scored_items() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "repo": "pvginkel/DesignAssistant",
                        "namespace": "pvginkel",
                        "name": "DesignAssistant",
                        "distance": 2,
                    }
                ]
            },
        )

    items = asyncio.run(_client(handler).search_repos("desinassist"))
    assert "q=desinassist" in seen["url"]
    assert items[0].distance == 2


# --- sessions ---------------------------------------------------------------------------


def test_list_session_cwds_gets_and_unwraps_envelope() -> None:  # TC-02a (BT-01)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={
                "cwds": ["DesignAssistant", "DesignAssistant/docs"],
                "configuredCwd": "DesignAssistant",
            },
        )

    cwds = asyncio.run(_client(handler).list_session_cwds("e-1"))
    assert seen["method"] == "GET"
    assert seen["url"] == "http://controller:8080/environments/e-1/sessions/cwds"
    assert seen["auth"] == "Bearer api-token"
    # the envelope is unwrapped to a plain ordered list of path strings
    assert cwds == ["DesignAssistant", "DesignAssistant/docs"]


def test_start_session_no_cwd_posts_no_body_and_parses_result() -> None:  # TC-02 (BT-03)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = request.content
        return httpx.Response(
            200, json={"name": "claude-2", "state": "running", "sessionId": "8c1f"}
        )

    result = asyncio.run(_client(handler).start_session("e-1"))
    assert seen["method"] == "POST"
    assert seen["url"] == "http://controller:8080/environments/e-1/sessions"
    assert seen["auth"] == "Bearer api-token"
    assert seen["body"] == b""  # cwd=None → no request body (byte-for-byte today's behaviour)
    assert result.name == "claude-2"
    assert result.session_id == "8c1f"


def test_start_session_with_cwd_posts_cwd_body() -> None:  # TC-02b (BT-02)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"name": "claude-2", "state": "running", "sessionId": "8c1f"}
        )

    result = asyncio.run(_client(handler).start_session("e-1", cwd="DesignAssistant/docs"))
    assert seen["method"] == "POST"
    assert seen["url"] == "http://controller:8080/environments/e-1/sessions"
    assert seen["body"] == {"cwd": "DesignAssistant/docs"}  # the chosen cwd is the JSON body
    assert result.name == "claude-2"


def test_stop_session_deletes_named_path_returns_none() -> None:  # TC-03
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(204)

    assert asyncio.run(_client(handler).stop_session("e-1", "claude-2")) is None
    assert seen["method"] == "DELETE"
    assert seen["url"] == "http://controller:8080/environments/e-1/sessions/claude-2"
    assert seen["auth"] == "Bearer api-token"


def test_session_404_raises_not_swallowed() -> None:  # TC-05
    """Unlike delete_environment, a 404 from a session call is a real refusal — it raises
    ControllerError carrying the parsed problem (status 404 preserved) and never returns None.
    The direct contrast to test_delete_404_is_success_returns_none."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404, json={"type": "not-found", "title": "unknown env", "status": 404}
        )

    try:
        asyncio.run(_client(handler).stop_session("e-1", "claude"))
        raise AssertionError("expected ControllerError — stop_session must not swallow 404")
    except ControllerError as exc:
        assert exc.status == 404
        assert exc.problem.type == "not-found"


def test_session_409_and_502_map_to_controller_error() -> None:  # TC-05/TC-06
    def conflict(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={"type": "conflict", "title": "env is not running", "status": 409},
            headers={"content-type": "application/problem+json"},
        )

    try:
        asyncio.run(_client(conflict).start_session("e-1"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 409
        assert exc.problem.type == "conflict"

    # A non-problem 502 body (e.g. plain text from a proxy) → synthesised problem (the _error
    # fallback), exercised on the session path.
    def bad_gateway(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    try:
        asyncio.run(_client(bad_gateway).stop_session("e-1", "claude"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 502
        assert exc.problem.type == "internal"


# --- restart ----------------------------------------------------------------------------


def test_restart_posts_the_bodyless_route_and_parses_the_environment() -> None:  # TS-03-01
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = request.content
        return httpx.Response(202, json=_env_json("e-1", status="running"))

    result = asyncio.run(_client(handler).restart_environment("e-1"))
    assert seen["method"] == "POST"
    assert seen["url"] == "http://controller:8080/environments/e-1/restart"
    assert seen["auth"] == "Bearer api-token"
    assert not seen["body"]  # request-less: there is no mode left to choose
    assert result.env_id == "e-1"
    assert result.status == EnvStatus.running


def test_restart_refusal_raises_carrying_title_and_detail() -> None:  # TS-03-03 / R9
    # The 422 is the dev-recovery story's whole payload: the client must hand the refusal on
    # intact so the generic refusal renderer can print the composition error, never swallow it.
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "type": "validation-error",
                "title": ".kubecoder/config.yaml is invalid",
                "status": 422,
                "detail": "ports.0.port: input should be a valid integer",
            },
            headers={"content-type": "application/problem+json"},
        )

    try:
        asyncio.run(_client(handler).restart_environment("e-1"))
        raise AssertionError("expected ControllerError — restart must not swallow the 422")
    except ControllerError as exc:
        assert exc.status == 422
        assert exc.problem.title == ".kubecoder/config.yaml is invalid"
        assert exc.problem.detail == "ports.0.port: input should be a valid integer"


def test_open_stream_gets_the_fleet_stream_with_no_position() -> None:
    # The subscription's request shaping: GET /stream, the bot's own bearer, the SSE Accept — and
    # NOTHING that claims a position. The controller holds this client's notification cursor and
    # replays from it, so a Last-Event-ID header would be a second, untrusted source of truth.
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b": keepalive\n\n",
        )

    async def read() -> list[str]:
        async with _client(handler).open_stream() as lines:
            return [line async for line in lines]

    assert asyncio.run(read()) == [": keepalive", ""]
    assert seen["method"] == "GET"
    assert seen["url"] == "http://controller:8080/stream"
    assert seen["headers"]["authorization"] == "Bearer api-token"
    assert seen["headers"]["accept"] == "text/event-stream"
    assert "last-event-id" not in seen["headers"]


def test_open_stream_ends_a_line_at_lf_alone() -> None:
    # The controller's JSON writes U+0085 raw; SSE ends a line at CR or LF, so a frame holding one
    # is one data line — even when it arrives cut across reads, the character's two bytes split.
    frame = 'event: notification\r\ndata: {"message":"Done\u0085 next."}\n\n'.encode()

    async def pieces() -> AsyncIterator[bytes]:
        for start in range(0, len(frame), 3):
            yield frame[start : start + 3]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=pieces())

    async def read() -> list[str]:
        async with _client(handler).open_stream() as lines:
            return [line async for line in lines]

    assert asyncio.run(read()) == [
        "event: notification",
        'data: {"message":"Done\u0085 next."}',
        "",
    ]


def test_open_stream_raises_on_a_refused_bearer() -> None:
    # A non-2xx is the subscriber's reconnect path, so it must surface as an httpx status error
    # rather than being handed over as an empty stream.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"type": "forbidden", "title": "nope", "status": 403})

    async def read() -> None:
        async with _client(handler).open_stream():
            pass

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(read())


# --- clients (187) ----------------------------------------------------------------------


def test_list_clients_gets_and_unwraps_envelope() -> None:  # 187 V08
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={
                "items": [
                    {"name": "bot", "source": "static"},
                    {"name": "vscode-laptop", "source": "minted"},
                ]
            },
        )

    clients = asyncio.run(_client(handler).list_clients())
    assert seen["method"] == "GET"
    assert seen["url"] == "http://controller:8080/clients"
    assert seen["auth"] == "Bearer api-token"
    assert [(c.name, c.source) for c in clients] == [
        ("bot", ClientSource.static),
        ("vscode-laptop", ClientSource.minted),
    ]


def test_revoke_client_deletes_named_path_returns_none() -> None:  # 187 V26
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(204)

    assert asyncio.run(_client(handler).revoke_client("vscode-laptop")) is None
    assert seen["method"] == "DELETE"
    assert seen["url"] == "http://controller:8080/clients/vscode-laptop"
    assert seen["auth"] == "Bearer api-token"


def test_revoke_client_404_and_409_raise_not_swallowed() -> None:  # 187 V26
    """Unlike delete_environment, a 404 here is a real refusal: the store holds no record under
    that name, so the screen the operator tapped no longer describes it. The 409 (a
    chart-provisioned client, which keeps restart-to-revoke) raises the same way."""

    def gone(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404, json={"type": "not-found", "title": "No such client", "status": 404}
        )

    try:
        asyncio.run(_client(gone).revoke_client("vscode-laptop"))
        raise AssertionError("expected ControllerError — revoke_client must not swallow 404")
    except ControllerError as exc:
        assert exc.status == 404

    def chart(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={"type": "conflict", "title": "that client is chart-provisioned", "status": 409},
        )

    try:
        asyncio.run(_client(chart).revoke_client("bot"))
        raise AssertionError("expected ControllerError — a static client is refused")
    except ControllerError as exc:
        assert exc.status == 409
        assert exc.problem.type == "conflict"


# --- timers (228) -------------------------------------------------------------------------

_TIMER_JSON = {
    "timerId": "3f9a1c2e",
    "repo": "KubeCoderApp/KubeCoder",
    "title": "Nightly triage",
    "prompt": "Triage the open issues.",
    "cron": "0 3 * * *",
    "timezone": "Europe/Amsterdam",
    "createdAt": "2026-09-18T08:00:00Z",
    "nextRunAt": "2026-09-19T01:00:00Z",
    "running": {
        "scheduledFor": "2026-09-18T09:00:00Z",
        "startedAt": "2026-09-18T09:00:00Z",
        "startedEnvironment": False,
    },
    "lastForcedStop": None,
    "failedRuns": None,
    "retryAt": None,
    "inError": False,
}


def test_delete_timer_deletes_the_timer_path_returns_none() -> None:  # 228 V06
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(204)

    assert asyncio.run(_client(handler).delete_timer("3f9a1c2e")) is None
    assert (seen["method"], seen["url"]) == ("DELETE", "http://controller:8080/timers/3f9a1c2e")
    assert seen["auth"] == "Bearer api-token"


def test_run_timer_posts_the_bodyless_run_route_and_parses_the_timer() -> None:  # 228 V06
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["body"] = request.content
        return httpx.Response(202, json=_TIMER_JSON)

    timer = asyncio.run(_client(handler).run_timer("3f9a1c2e"))
    assert (seen["method"], seen["url"]) == ("POST", "http://controller:8080/timers/3f9a1c2e/run")
    assert seen["body"] == b""
    assert timer.timer_id == "3f9a1c2e" and timer.running is not None


@pytest.mark.parametrize(
    ("status", "slug"), [(404, "not-found"), (409, "conflict")], ids=["unknown", "in-flight"]
)
def test_a_refused_timer_call_raises_never_swallowed(status: int, slug: str) -> None:  # 228 V06
    # Unlike delete_environment, a 404 is a refusal here too: the screen the operator tapped no
    # longer describes the timers. Run now's 409 while a run is in flight raises the same way.
    def refused(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"type": slug, "title": "refused", "status": status})

    for call in (
        lambda c: c.delete_timer("3f9a1c2e"),
        lambda c: c.run_timer("3f9a1c2e"),
    ):
        with pytest.raises(ControllerError) as caught:
            asyncio.run(call(_client(refused)))
        assert (caught.value.status, caught.value.problem.type) == (status, slug)


# --- client enrollment (187) --------------------------------------------------------------

# A 22-character request id — what ``secrets.token_urlsafe(16)`` produces, the width the controller
# mints and the bot's approve/deny buttons carry inline.
REQUEST_ID = "Jx7q2fL0aQ9vBn3wRt8sYz"


def test_approve_and_deny_post_the_guarded_answer_routes() -> None:  # 187 V11
    def answered(method_name: str) -> dict:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["method"] = request.method
            seen["url"] = str(request.url)
            seen["auth"] = request.headers.get("authorization")
            return httpx.Response(204)

        assert asyncio.run(getattr(_client(handler), method_name)(REQUEST_ID)) is True
        return seen

    for method_name, segment in (("approve_enrollment", "approve"), ("deny_enrollment", "deny")):
        seen = answered(method_name)
        assert seen["method"] == "POST"
        assert seen["url"] == f"http://controller:8080/clients/enrollments/{REQUEST_ID}/{segment}"
        assert seen["auth"] == "Bearer api-token"  # the answer routes are operator-guarded


def test_answering_a_request_no_longer_pending_is_false_not_an_error() -> None:  # 187 V11
    """The one status this client translates instead of raising: a 404 means the controller no
    longer holds the request pending — answered from another chat's copy of the same broadcast, or
    expired past its TTL — which is a terminal outcome of the flow, not a refusal to render."""

    def gone(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={
                "type": "not-found",
                "title": "that enrollment request is no longer pending",
                "status": 404,
            },
        )

    assert asyncio.run(_client(gone).approve_enrollment(REQUEST_ID)) is False
    assert asyncio.run(_client(gone).deny_enrollment(REQUEST_ID)) is False


def test_any_other_enrollment_answer_failure_still_raises() -> None:  # 187 V11
    # Only the 404 is translated: a controller that refuses or breaks must still reach the
    # dispatcher's inline refusal, leaving the prompt's controls in place to retry from.
    def broken(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503, json={"type": "internal", "title": "upstream unavailable", "status": 503}
        )

    try:
        asyncio.run(_client(broken).approve_enrollment(REQUEST_ID))
        raise AssertionError("expected ControllerError — only a 404 is translated")
    except ControllerError as exc:
        assert exc.status == 503
