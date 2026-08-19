from __future__ import annotations

import asyncio
import json

import httpx
import pytest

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
                    },
                    {
                        "name": "claude-2",
                        "title": "Porting the title algorithm",
                        "state": "stopped",
                        "mode": "interactive",
                        "cwd": "DesignAssistant",
                        "lastActivityAt": "2026-06-16T18:10:02Z",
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


def test_list_cwds_targets_pod_ip_with_bearer() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["auth"] = request.headers.get("authorization", "")
        return httpx.Response(200, json={"cwds": ["DA", "DA/packages", "Other"]})

    result = asyncio.run(_client(handler).list_cwds("10.2.0.9", "env-token"))

    assert seen["url"] == "http://10.2.0.9:44555/sessions/cwds"
    assert seen["method"] == "GET"
    assert seen["auth"] == "Bearer env-token"
    assert result.cwds == ["DA", "DA/packages", "Other"]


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

    result = asyncio.run(_client(handler).start_session("10.2.0.9", "env-token", "DA/packages"))

    assert seen["url"] == "http://10.2.0.9:44555/sessions"
    assert seen["method"] == "POST"
    assert seen["json"] == {"cwd": "DA/packages"}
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
        return httpx.Response(200, json={"name": "a/b c", "state": "running", "sessionId": "x"})

    asyncio.run(_client(handler).clear_session("10.2.0.9", "t", "a/b c"))

    assert seen["raw_path"] == "/sessions/a%2Fb%20c/clear"


def test_clear_session_posts_and_parses_op_result() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        return httpx.Response(200, json={"name": "claude", "state": "running", "sessionId": "9d2a"})

    result = asyncio.run(_client(handler).clear_session("10.2.0.9", "t", "claude"))

    assert seen["url"] == "http://10.2.0.9:44555/sessions/claude/clear"
    assert seen["method"] == "POST"
    assert result.name == "claude"
    assert result.session_id == "9d2a"


def test_clear_session_raises_on_non_2xx() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(_client(handler).clear_session("10.2.0.9", "t", "claude"))


def test_start_session_raises_on_non_2xx() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(_client(handler).start_session("10.2.0.9", "env-token"))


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
        return httpx.Response(200, json={"ok": True, "exitCode": 0, "output": "root: build [OK]\n"})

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
        return httpx.Response(200, json={"ok": True, "exitCode": 0, "output": ""})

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


# --- ack_setup_final (slice 160) -------------------------------------------------------


def test_ack_setup_final_posts_bodyless_with_bearer() -> None:
    # TS-160-10: POST /setup/final-ack with the Bearer (control) token and no body; the worker's
    # 204 returns normally.
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["auth"] = request.headers.get("authorization", "")
        seen["content"] = request.content
        return httpx.Response(204)

    asyncio.run(_client(handler).ack_setup_final("10.2.0.9", "control-tok"))

    assert seen["url"] == "http://10.2.0.9:44555/setup/final-ack"
    assert seen["method"] == "POST"
    assert seen["auth"] == "Bearer control-tok"
    assert seen["content"] == b""


def test_ack_setup_final_connect_error_maps_to_unreachable() -> None:
    # TS-160-11: a transport failure → WorkerUnreachable, which _refresh swallows so the pull it
    # follows still reconciles.
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(WorkerUnreachable):
        asyncio.run(_client(handler).ack_setup_final("10.2.0.9", "control-tok"))


def test_ack_setup_final_raises_on_non_2xx() -> None:
    # TS-160-12: a worker non-2xx surfaces as HTTPStatusError — also in _refresh's swallow set.
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(_client(handler).ack_setup_final("10.2.0.9", "control-tok"))
