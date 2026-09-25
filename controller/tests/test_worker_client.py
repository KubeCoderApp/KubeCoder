from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from kubecoder_contracts import HeadlessCreateRequest, SessionStartRequest, SshdHostIdentity
from kubecoder_controller.worker_client import WorkerClient, WorkerUnreachable


def _client(handler) -> WorkerClient:
    return WorkerClient(httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_start_tunnel_targets_pod_ip_with_bearer() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["auth"] = request.headers.get("authorization", "")
        return httpx.Response(200, json={"state": "active", "url": "https://vscode.dev/tunnel/x"})

    status = asyncio.run(_client(handler).start_tunnel("10.2.0.9", "env-token"))

    assert seen["url"] == "http://10.2.0.9:44555/capabilities/code-tunnel/start"
    assert seen["method"] == "POST"
    assert seen["auth"] == "Bearer env-token"
    assert status.state == "active"
    assert status.url == "https://vscode.dev/tunnel/x"


def test_get_tunnel_parses_login_required() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "state": "login_required",
                "verificationUri": "https://github.com/login/device",
                "userCode": "ABCD-1234",
            },
        )

    status = asyncio.run(_client(handler).get_tunnel("10.2.0.9", "t"))
    assert status.state == "login_required"
    assert status.user_code == "ABCD-1234"


def test_stop_tunnel_accepts_204() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/capabilities/code-tunnel/stop"
        return httpx.Response(204)

    asyncio.run(_client(handler).stop_tunnel("10.2.0.9", "t"))  # no raise


def test_connect_error_maps_to_unreachable() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(WorkerUnreachable):
        asyncio.run(_client(handler).get_status("10.2.0.9", "t"))


def test_list_sessions_targets_pod_ip_with_bearer() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["auth"] = request.headers.get("authorization", "")
        return httpx.Response(
            200,
            json={
                "sessions": [
                    {
                        "name": "claude",
                        "title": "Reviewing the deploy chart",
                        "state": "running",
                        "mode": "interactive",
                        "cwd": "DesignAssistant",
                        "lastActivityAt": "2026-06-16T18:40:11Z",
                        "working": True,
                    },
                    {
                        "name": "claude-2",
                        "title": "Porting the title algorithm",
                        "state": "stopped",
                        "mode": "interactive",
                        "cwd": "DesignAssistant",
                        "lastActivityAt": "2026-06-16T18:10:02Z",
                        "working": False,
                    },
                ]
            },
        )

    result = asyncio.run(_client(handler).list_sessions("10.2.0.9", "env-token"))

    assert seen["url"] == "http://10.2.0.9:44555/sessions"
    assert seen["method"] == "GET"
    assert seen["auth"] == "Bearer env-token"
    assert [s.name for s in result.sessions] == ["claude", "claude-2"]
    assert [s.state for s in result.sessions] == ["running", "stopped"]
    assert [s.working for s in result.sessions] == [True, False]


def test_list_cwds_targets_pod_ip_with_bearer() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["auth"] = request.headers.get("authorization", "")
        return httpx.Response(
            200, json={"cwds": ["DA", "DA/packages", "Other"], "configuredCwd": "DA"}
        )

    result = asyncio.run(_client(handler).list_cwds("10.2.0.9", "env-token"))

    assert seen["url"] == "http://10.2.0.9:44555/sessions/cwds"
    assert seen["method"] == "GET"
    assert seen["auth"] == "Bearer env-token"
    assert result.cwds == ["DA", "DA/packages", "Other"]
    assert result.configured_cwd == "DA"


def test_start_session_posts_no_body_when_no_cwd() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["auth"] = request.headers.get("authorization", "")
        # Byte-for-byte today's wire: no JSON body, no Content-Type.
        seen["body"] = request.content
        seen["content_type"] = request.headers.get("content-type", "")
        return httpx.Response(
            200, json={"name": "claude-2", "state": "running", "sessionId": "8c1f"}
        )

    result = asyncio.run(_client(handler).start_session("10.2.0.9", "env-token"))

    assert seen["url"] == "http://10.2.0.9:44555/sessions"
    assert seen["method"] == "POST"
    assert seen["auth"] == "Bearer env-token"
    assert seen["body"] == b""
    assert seen["content_type"] == ""
    assert result.name == "claude-2"
    assert result.state == "running"
    assert result.session_id == "8c1f"


def test_start_session_sends_cwd_body_when_given() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["json"] = json.loads(request.content)
        return httpx.Response(
            200, json={"name": "claude-2", "state": "running", "sessionId": "8c1f"}
        )

    result = asyncio.run(
        _client(handler).start_session(
            "10.2.0.9", "env-token", SessionStartRequest(cwd="DA/packages")
        )
    )

    assert seen["url"] == "http://10.2.0.9:44555/sessions"
    assert seen["method"] == "POST"
    assert seen["json"] == {"cwd": "DA/packages"}
    assert result.name == "claude-2"


def test_start_session_forwards_the_start_body_verbatim() -> None:
    # slice 211: the start body is a verbatim camelCase dump, so the first instruction reaches the
    # worker unread by the controller. `exclude_none` drops the unset half — an instruction-only
    # start posts no `cwd` key at all, not an explicit null the worker would have to tolerate.
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["json"] = json.loads(request.content)
        return httpx.Response(
            200, json={"name": "claude-2", "state": "running", "sessionId": "8c1f"}
        )

    asyncio.run(
        _client(handler).start_session(
            "10.2.0.9", "env-token", SessionStartRequest(initial_prompt="Run the tests.")
        )
    )
    assert seen["json"] == {"initialPrompt": "Run the tests."}

    asyncio.run(
        _client(handler).start_session(
            "10.2.0.9",
            "env-token",
            SessionStartRequest(cwd="DA/packages", initial_prompt="Run the tests."),
        )
    )
    assert seen["json"] == {"cwd": "DA/packages", "initialPrompt": "Run the tests."}


def test_create_headless_sends_the_create_fields_as_the_camelcase_body() -> None:
    # slice 194: the create body is a verbatim camelCase dump of the request, so a knob the
    # controller knows nothing about still reaches the worker. `enableCrossSessionMessaging` is
    # `False`-defaulted, and a `False` bool rides the body — `exclude_none` drops absent optionals,
    # never a flag whose default is what the worker acts on.
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["json"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "name": "claude-2",
                "title": "a headless turn",
                "mode": "headless",
                "cwd": "/work/DA",
                "lastActivityAt": "2026-09-01T10:00:00Z",
                "status": "idle",
            },
        )

    request = HeadlessCreateRequest(cwd="DA/pkg", enable_cross_session_messaging=True)
    result = asyncio.run(_client(handler).create_headless("10.2.0.9", "env-token", request))

    assert seen["url"] == "http://10.2.0.9:44555/sessions/headless"
    assert seen["json"] == {
        "cwd": "DA/pkg",
        "env": [],
        "disableSlashCommands": False,
        "strictMcpConfig": False,
        "mcpConfig": [],
        "enableCrossSessionMessaging": True,
    }
    assert result.name == "claude-2"


def test_stop_session_deletes_by_name_and_accepts_204() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        return httpx.Response(204)

    asyncio.run(_client(handler).stop_session("10.2.0.9", "t", "claude-2"))  # no raise

    assert seen["url"] == "http://10.2.0.9:44555/sessions/claude-2"
    assert seen["method"] == "DELETE"


def test_session_name_is_percent_encoded_in_path() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["raw_path"] = request.url.raw_path.decode()
        return httpx.Response(204)

    asyncio.run(_client(handler).stop_session("10.2.0.9", "t", "a/b c"))

    assert seen["raw_path"] == "/sessions/a%2Fb%20c"


def test_start_session_raises_on_non_2xx() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(_client(handler).start_session("10.2.0.9", "env-token"))


# --- deliver_to_session (slice 234) --------------------------------------------------------


def test_deliver_to_session_posts_the_message_to_the_sessions_inbox() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["auth"] = request.headers.get("authorization", "")
        seen["json"] = json.loads(request.content)
        return httpx.Response(204)

    asyncio.run(_client(handler).deliver_to_session("10.2.0.9", "control-tok", "claude-2", "hi"))

    assert seen["url"] == "http://10.2.0.9:44555/sessions/claude-2/inbox"
    assert seen["method"] == "POST"
    assert seen["auth"] == "Bearer control-tok"
    assert seen["json"] == {"message": "hi"}


def test_deliver_to_session_raises_the_workers_refusal() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503, json={"type": "session-unavailable", "title": "t", "status": 503}
        )

    with pytest.raises(httpx.HTTPStatusError) as caught:
        asyncio.run(_client(handler).deliver_to_session("10.2.0.9", "t", "claude", "hi"))
    assert caught.value.response.status_code == 503


# --- set_env_name (slice 052, EP-02) ---------------------------------------------------


def test_set_env_name_posts_name_body_with_bearer() -> None:
    # TS-05-01: POST /env-name with body {"name": ...} + the Bearer (control) token; 204 returns
    # normally.
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["auth"] = request.headers.get("authorization", "")
        seen["json"] = json.loads(request.content)
        return httpx.Response(204)

    asyncio.run(_client(handler).set_env_name("10.2.0.9", "control-tok", "my-env"))

    assert seen["url"] == "http://10.2.0.9:44555/env-name"
    assert seen["method"] == "POST"
    assert seen["auth"] == "Bearer control-tok"
    assert seen["json"] == {"name": "my-env"}


def test_set_env_name_sends_empty_string_on_clear() -> None:
    # TS-05-02: a clear is the empty string in the body (the worker removes the file).
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["json"] = json.loads(request.content)
        return httpx.Response(204)

    asyncio.run(_client(handler).set_env_name("10.2.0.9", "control-tok", ""))

    assert seen["json"] == {"name": ""}


def test_set_env_name_connect_error_maps_to_unreachable() -> None:
    # TS-05-03: a transport failure → WorkerUnreachable, so the rename caller can swallow it
    # (CT-07).
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(WorkerUnreachable):
        asyncio.run(_client(handler).set_env_name("10.2.0.9", "control-tok", "x"))


def test_set_env_name_raises_on_non_2xx() -> None:
    # A worker non-2xx surfaces as HTTPStatusError (the rename caller swallows it too — CT-07).
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(_client(handler).set_env_name("10.2.0.9", "control-tok", "x"))


# --- projects (slice 076) --------------------------------------------------------------


def test_list_projects_targets_pod_ip_with_bearer() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["auth"] = request.headers.get("authorization", "")
        return httpx.Response(
            200,
            json={
                "projects": [
                    {
                        "project": "root",
                        "description": "the monorepo",
                        "cwd": "KubeCoder",
                        "repo": "KubeCoder",
                    },
                    {"project": "worker", "cwd": "KubeCoder/worker", "repo": "KubeCoder"},
                ]
            },
        )

    result = asyncio.run(_client(handler).list_projects("10.2.0.9", "env-token"))

    assert seen["url"] == "http://10.2.0.9:44555/projects"
    assert seen["method"] == "GET"
    assert seen["auth"] == "Bearer env-token"
    assert [p.project for p in result.projects] == ["root", "worker"]
    assert [p.repo for p in result.projects] == ["KubeCoder", "KubeCoder"]
    assert result.projects[1].description is None  # absent in the wire → None


def test_run_project_command_posts_no_body_when_no_selector() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        # Byte-for-byte the bodyless wire: no JSON body, no Content-Type (= all components).
        seen["body"] = request.content
        seen["content_type"] = request.headers.get("content-type", "")
        return httpx.Response(
            200,
            json={"ok": True, "exitCode": 0, "output": "root: build [OK]\n", "nothingRan": False},
        )

    result = asyncio.run(
        _client(handler).run_project_command("10.2.0.9", "env-token", "build", None)
    )

    assert seen["url"] == "http://10.2.0.9:44555/projects/build"
    assert seen["method"] == "POST"
    assert seen["body"] == b""
    assert seen["content_type"] == ""
    assert result.ok is True
    assert result.exit_code == 0


def test_run_project_command_sends_selector_body_when_given() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["json"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "ok": False,
                "exitCode": 1,
                "output": "worker: go test ./...    [FAILED]\n",
                "nothingRan": False,
            },
        )

    result = asyncio.run(
        _client(handler).run_project_command("10.2.0.9", "env-token", "test", "worker")
    )

    assert seen["url"] == "http://10.2.0.9:44555/projects/test"
    assert seen["json"] == {"project": "worker"}
    # A command that RUNS but FAILS is a normal 200 result (ok=false), never an HTTP error.
    assert result.ok is False
    assert result.exit_code == 1
    assert "FAILED" in result.output


def test_run_project_command_verb_is_percent_encoded_in_path() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["raw_path"] = request.url.raw_path.decode()
        return httpx.Response(
            200, json={"ok": True, "exitCode": 0, "output": "", "nothingRan": False}
        )

    asyncio.run(_client(handler).run_project_command("10.2.0.9", "t", "a/b", None))

    assert seen["raw_path"] == "/projects/a%2Fb"


def test_run_project_command_raises_on_non_2xx() -> None:
    # A worker 404 (unknown verb/component) / 500 (malformed manifest) surfaces as HTTPStatusError,
    # which ProjectService maps to the controller's 404 / 500.
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(_client(handler).run_project_command("10.2.0.9", "t", "build", None))


def test_list_projects_connect_error_maps_to_unreachable() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(WorkerUnreachable):
        asyncio.run(_client(handler).list_projects("10.2.0.9", "t"))


def test_put_sshd_host_identity_sends_the_whole_identity() -> None:
    # §4.2 step 3: PUT /capabilities/sshd/host-identity with the camelCase body, the control-token
    # bearer, and a 204 that returns normally.
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["auth"] = request.headers.get("authorization", "")
        seen["json"] = json.loads(request.content)
        return httpx.Response(204)

    identity = SshdHostIdentity(private_key="KEY", certificate="CERT")
    asyncio.run(_client(handler).put_sshd_host_identity("10.2.0.9", "control-tok", identity))

    assert seen["url"] == "http://10.2.0.9:44555/capabilities/sshd/host-identity"
    assert seen["method"] == "PUT"
    assert seen["auth"] == "Bearer control-tok"
    assert seen["json"] == {"privateKey": "KEY", "certificate": "CERT"}


def test_put_sshd_host_identity_sends_an_explicit_null_certificate() -> None:
    # A bare key is `certificate: null`, NOT an omitted key: the worker reads the null as "no
    # certificate in play" and removes the one it holds.
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["json"] = json.loads(request.content)
        return httpx.Response(204)

    identity = SshdHostIdentity(private_key="KEY")
    asyncio.run(_client(handler).put_sshd_host_identity("10.2.0.9", "t", identity))

    assert seen["json"] == {"privateKey": "KEY", "certificate": None}
