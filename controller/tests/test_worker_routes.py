"""CN-07 (surface ③ route-inventory drift) — the WorkerClient's ``(method, path-template)`` call
set must be a SUBSET of the shared ``contracts_fixtures/surface3_routes.json`` fixture (the fixture
is a superset: it also carries ``GET /readyz``, ``GET /notifications``, and the headless
``GET /sessions/headless/{name}/response`` SSE — none of which the buffered WorkerClient calls;
the response SSE is streamed by ``SessionService`` on a dedicated client, not this buffered client).
The status dimension is asserted Go-side by the worker run against the same fixture; here we compare
only ``(method, path)``.

The client calls are enumerated over a real ``httpx.MockTransport`` seam (the same seam
``test_worker_client.py`` uses), with each name-parameterized path normalized back to its
``{name}`` template. A one-sided rename on either side reds the subset check (negative-drift test).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx

from kubecoder_controller.worker_client import WorkerClient

# Canned per-path response bodies, copied verbatim from the shapes ``test_worker_client.py`` drives
# (the real worker's response shapes) so each call's parser is satisfied and never raises mid-drive.
_TUNNEL_BODY = {"state": "active", "url": "https://vscode.dev/tunnel/x"}
_WORKER_STATUS_BODY = {
    "envId": "NAME",
    "phase": "ready",
    "claudeCode": {"enabled": True, "sessionState": "running"},
    "codeTunnel": {"state": "inactive"},
    "setupFinal": False,
}
_SESSION_LIST_BODY = {
    "sessions": [
        {
            "name": "claude",
            "title": "Reviewing the deploy chart",
            "state": "running",
            "mode": "interactive",
            "cwd": "DesignAssistant",
            "lastActivityAt": "2026-06-16T18:40:11Z",
        }
    ]
}
_CWDS_BODY = {"cwds": ["DA", "DA/packages", "Other"]}
_OP_RESULT_BODY = {"name": "claude-2", "state": "running", "sessionId": "8c1f"}
_STATUS_SNAPSHOT_BODY = {
    "name": "claude",
    "title": "Reviewing the deploy chart",
    "mode": "headless",
    "cwd": "DesignAssistant",
    "lastActivityAt": "2026-06-16T18:40:11Z",
    "status": "idle",
}
_SESSION_LOG_BODY = {"lines": ["[00:01] started", "[00:02] done"]}
_PROJECT_LIST_BODY = {
    "projects": [
        {"project": "root", "description": "the monorepo", "cwd": "KubeCoder", "repo": "KubeCoder"}
    ]
}
_PROJECT_COMMAND_BODY = {"ok": True, "exitCode": 0, "output": "root: build    [OK]\n"}

_POD_IP = "10.2.0.9"
_TOKEN = "env-token"
_NAME = "NAME"  # no special chars → quote() is identity, so the path segment stays literal ``NAME``
_VERB = "VERB"  # a placeholder {verb} segment, normalized back to the fixture's ``{verb}`` template


def _canned_response(method: str, path: str) -> httpx.Response:
    if path == "/status":
        return httpx.Response(200, json=_WORKER_STATUS_BODY)
    if path in ("/capabilities/code-tunnel", "/capabilities/code-tunnel/start"):
        return httpx.Response(200, json=_TUNNEL_BODY)
    if path == "/capabilities/code-tunnel/stop":
        return httpx.Response(204)
    if path == "/sessions" and method == "GET":
        return httpx.Response(200, json=_SESSION_LIST_BODY)
    if path == "/sessions/cwds":
        return httpx.Response(200, json=_CWDS_BODY)
    if path == "/sessions" and method == "POST":
        return httpx.Response(200, json=_OP_RESULT_BODY)
    if path == "/sessions/headless" and method == "POST":  # create-headless
        return httpx.Response(200, json=_STATUS_SNAPSHOT_BODY)
    if path.endswith("/messages"):  # POST send → 202, no body
        return httpx.Response(202)
    if path.endswith("/log"):  # GET headless condensed-log head/tail
        return httpx.Response(200, json=_SESSION_LOG_BODY)
    if path.endswith("/interrupt"):  # POST interrupt → 204
        return httpx.Response(204)
    if path.endswith("/clear"):
        return httpx.Response(200, json=_OP_RESULT_BODY)
    if path == "/env-name":
        return httpx.Response(204)
    if path == "/setup/final-ack":
        return httpx.Response(204)
    if path == "/projects" and method == "GET":
        return httpx.Response(200, json=_PROJECT_LIST_BODY)
    if path.startswith("/projects/") and method == "POST":  # POST /projects/{verb}
        return httpx.Response(200, json=_PROJECT_COMMAND_BODY)
    if path.startswith("/sessions/"):
        if method == "GET":  # GET /sessions/{name} — unified status snapshot
            return httpx.Response(200, json=_STATUS_SNAPSHOT_BODY)
        return httpx.Response(204)  # DELETE /sessions/{name}
    raise AssertionError(f"unexpected worker call: {method} {path}")


_TEMPLATE = {_NAME: "{name}", _VERB: "{verb}"}


def _normalize_path(path: str) -> str:
    # Replace each literal placeholder segment (``NAME``/``VERB``) with its fixture template.
    return "/".join(_TEMPLATE.get(seg, seg) for seg in path.split("/"))


def _record_client_routes() -> set[tuple[str, str]]:
    recorded: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append((request.method, request.url.path))
        return _canned_response(request.method, request.url.path)

    client = WorkerClient(httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    async def drive() -> None:
        await client.get_tunnel(_POD_IP, _TOKEN)
        await client.start_tunnel(_POD_IP, _TOKEN)
        await client.stop_tunnel(_POD_IP, _TOKEN)
        await client.get_status(_POD_IP, _TOKEN)
        await client.list_sessions(_POD_IP, _TOKEN)
        await client.list_cwds(_POD_IP, _TOKEN)
        await client.start_session(_POD_IP, _TOKEN)
        await client.stop_session(_POD_IP, _TOKEN, _NAME)
        await client.set_env_name(_POD_IP, _TOKEN, _NAME)
        await client.clear_session(_POD_IP, _TOKEN, _NAME)
        # 160 setup finality — the controller's acknowledgement of a cached final setup status.
        await client.ack_setup_final(_POD_IP, _TOKEN)
        # 075 headless drive — the buffered ops (the response SSE is streamed separately).
        await client.create_headless(_POD_IP, _TOKEN, None)
        await client.send_headless(_POD_IP, _TOKEN, _NAME, "hello")
        await client.get_session_log(_POD_IP, _TOKEN, _NAME, None, None)
        await client.interrupt_headless(_POD_IP, _TOKEN, _NAME)
        await client.get_session_status(_POD_IP, _TOKEN, _NAME, None)
        # 076 projects — the env-wide list + the `kc project <verb>` runner.
        await client.list_projects(_POD_IP, _TOKEN)
        await client.run_project_command(_POD_IP, _TOKEN, _VERB, None)

    asyncio.run(drive())
    return {(method, _normalize_path(path)) for method, path in recorded}


def _fixture_routes() -> set[tuple[str, str]]:
    fixture_path = (
        Path(__file__).resolve().parents[2] / "contracts_fixtures" / "surface3_routes.json"
    )
    entries = json.loads(fixture_path.read_text(encoding="utf-8"))
    return {(entry["method"], entry["path"]) for entry in entries}


def test_worker_client_routes_are_subset_of_fixture() -> None:
    # TS-CN-07-01: the WorkerClient's (method, path) call set is a SUBSET of the shared fixture.
    client_routes = _record_client_routes()
    fixture_routes = _fixture_routes()
    # Non-empty both sides guards against a silently-empty enumeration/fixture making the subset
    # vacuously true (the no-silent-fail-open rule).
    assert client_routes, "no worker-client routes were recorded"
    assert fixture_routes, "the surface3 route fixture is empty"
    assert client_routes <= fixture_routes, (
        f"worker-client routes drifted from the fixture: {client_routes - fixture_routes}"
    )


def test_subset_check_reds_on_one_sided_drift() -> None:
    # TS-CN-07-02: a simulated one-sided drift (a bogus route the fixture lacks) reds the subset
    # check — proving the assertion is not vacuous.
    client_routes = _record_client_routes()
    fixture_routes = _fixture_routes()
    drifted = client_routes | {("GET", "/does-not-exist")}
    assert not (drifted <= fixture_routes)
