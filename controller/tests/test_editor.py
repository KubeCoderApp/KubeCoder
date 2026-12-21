"""The editor token's route, ``GET /environments/{envId}/editor/token``, driven through the real app
and the real ``WorkerClient`` over an ``httpx.MockTransport`` that answers as the worker's
``GET /capabilities/editor/token`` does.

What it pins: the token comes back in the body alone and is read from the worker on every call;
the route runs the worker-proxied gate and maps the worker's own refusal; the env's self-action
token is refused it while any named client may call it; and the token reaches no read, no pushed
frame and no log line.
"""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass, field
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from kubecoder_controller.app import create_app
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.context import ControllerContext
from kubecoder_controller.errors import (
    ENV_NOT_READY_TITLE,
    ENV_REQUEST_FAILED_DETAIL,
    ENV_UNREACHABLE_TITLE,
)
from kubecoder_controller.live import LivePod
from kubecoder_controller.metadata import EnvOp, MetadataStore

from .conftest import FakeCoreV1, make_context, write_env

ENV_ID = "pvginkel-da-abc123"
POD_IP = "10.42.3.17"
CONTROL_TOKEN = "control-token-xyz"
SELF_ACTION_TOKEN = f"{ENV_ID}.self-action-body"
EDITOR_TOKEN = "9f2c4e7a1b3d5f60718293a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4"
BOT = {"Authorization": "Bearer test-token"}  # sample_settings' `bot` client
MCP = {"Authorization": "Bearer mcp-test-token"}  # sample_settings' `mcp` client
ROUTE = f"/environments/{ENV_ID}/editor/token"


@dataclass
class _Worker:
    """The worker's end of the transport: answers the token route with ``token``, or with
    ``status`` as the worker's problem+json, or refuses the connection; records every request."""

    token: str = EDITOR_TOKEN
    status: int = 200
    unreachable: bool = False
    requests: list[httpx.Request] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.unreachable:
            raise httpx.ConnectError("connection refused", request=request)
        if self.status != 200:
            return httpx.Response(
                self.status,
                json={"type": "capability-unavailable", "title": "no token", "status": self.status},
            )
        return httpx.Response(200, json={"token": self.token})


def _app(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    worker: _Worker,
    *,
    pod: LivePod | None = None,
    control_token: bool = True,
) -> tuple[TestClient, ControllerContext]:
    """A running env (a ready pod on ``POD_IP`` unless ``pod`` says otherwise) whose Secret holds
    the control token and the self-action token, behind the real app."""
    core = FakeCoreV1()
    data = {"selfActionToken": base64.b64encode(SELF_ACTION_TOKEN.encode()).decode()}
    if control_token:
        data["controlToken"] = base64.b64encode(CONTROL_TOKEN.encode()).decode()
    core.secrets[f"{ENV_ID}-control"] = SimpleNamespace(data=data)
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    context = make_context(
        config, settings, metadata_store, core_v1=core, worker_transport=httpx.MockTransport(worker)
    )
    context.cache.set_pod(
        ENV_ID, pod or LivePod(phase="Running", ready=True, node_name="srvk8s4", pod_ip=POD_IP)
    )
    return TestClient(create_app(context)), context


def test_the_route_gives_the_workers_token_in_the_body_alone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = _Worker()
    client, _context = _app(config, settings, metadata_store, worker)

    resp = client.get(ROUTE, headers=BOT)

    assert resp.status_code == 200
    assert resp.json() == {"token": EDITOR_TOKEN}
    # The worker's own route on the pod's control port, authorized with the CONTROL token.
    [request] = worker.requests
    assert request.method == "GET"
    assert str(request.url) == f"http://{POD_IP}:44555/capabilities/editor/token"
    assert request.headers["authorization"] == f"Bearer {CONTROL_TOKEN}"
    # Nothing of the token is in the response's headers: the body is its one carrier.
    assert EDITOR_TOKEN not in str(resp.headers)


def test_each_call_reads_the_token_from_the_worker_afresh(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The controller keeps no copy: a token the worker holds differently answers differently, and
    # every call is a worker call.
    worker = _Worker()
    client, _context = _app(config, settings, metadata_store, worker)
    assert client.get(ROUTE, headers=BOT).json() == {"token": EDITOR_TOKEN}
    worker.token = "a" * 64
    assert client.get(ROUTE, headers=BOT).json() == {"token": "a" * 64}
    assert len(worker.requests) == 2


def test_any_named_client_may_call_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, _context = _app(config, settings, metadata_store, _Worker())
    assert client.get(ROUTE, headers=MCP).json() == {"token": EDITOR_TOKEN}


def test_the_envs_own_self_action_token_is_refused(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Off the self-action whitelist, which is default-deny: the env's own token on its own env is
    # forbidden before the worker is asked anything.
    worker = _Worker()
    client, _context = _app(config, settings, metadata_store, worker)

    resp = client.get(ROUTE, headers={"Authorization": f"Bearer {SELF_ACTION_TOKEN}"})

    assert resp.status_code == 403
    assert resp.json()["type"] == "forbidden"
    assert worker.requests == []


def test_an_unknown_env_is_not_found(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = _Worker()
    client, _context = _app(config, settings, metadata_store, worker)
    resp = client.get("/environments/netide-thing-def456/editor/token", headers=BOT)
    assert resp.status_code == 404
    assert resp.json()["type"] == "not-found"
    assert worker.requests == []


def test_a_stopped_env_is_refused_as_not_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = _Worker()
    client, context = _app(config, settings, metadata_store, worker)
    write_env(metadata_store, ENV_ID, "pvginkel/DA", op=EnvOp.stop)
    context.cache.set_pod(ENV_ID, None)
    assert client.get(f"/environments/{ENV_ID}", headers=BOT).json()["status"] == "stopped"
    resp = client.get(ROUTE, headers=BOT)
    assert resp.status_code == 409
    assert resp.json()["type"] == "conflict"
    assert worker.requests == []


@pytest.mark.parametrize(
    ("pod", "control_token"),
    [
        (LivePod(phase="Running", ready=True, node_name="srvk8s4", pod_ip=None), True),
        (None, False),
    ],
    ids=["no-pod-ip", "no-control-token"],
)
def test_an_env_the_controller_cannot_address_is_worker_unreachable(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    pod: LivePod | None,
    control_token: bool,
) -> None:
    worker = _Worker()
    client, _context = _app(
        config, settings, metadata_store, worker, pod=pod, control_token=control_token
    )
    resp = client.get(ROUTE, headers=BOT)
    assert resp.status_code == 502
    assert resp.json()["type"] == "worker-unreachable"
    assert resp.json()["title"] == ENV_NOT_READY_TITLE
    assert worker.requests == []


def test_a_worker_that_does_not_answer_is_worker_unreachable(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, _context = _app(config, settings, metadata_store, _Worker(unreachable=True))
    resp = client.get(ROUTE, headers=BOT)
    assert resp.status_code == 502
    assert resp.json()["type"] == "worker-unreachable"
    assert resp.json()["title"] == ENV_UNREACHABLE_TITLE


def test_an_editor_holding_no_token_is_capability_unavailable(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The worker's 409 — a start still ahead, or a token it could not write — keeps its own slug,
    # so a caller tells it from the gate's "start the env first" conflict.
    client, _context = _app(config, settings, metadata_store, _Worker(status=409))
    resp = client.get(ROUTE, headers=BOT)
    assert resp.status_code == 409
    assert resp.json()["type"] == "capability-unavailable"


def test_any_other_worker_failure_is_internal_with_curated_copy(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, _context = _app(config, settings, metadata_store, _Worker(status=500))
    resp = client.get(ROUTE, headers=BOT)
    assert resp.status_code == 500
    body = resp.json()
    assert body["type"] == "internal"
    assert body["detail"] == ENV_REQUEST_FAILED_DETAIL
    assert POD_IP not in resp.text  # the httpx error text stays in the log


@pytest.mark.parametrize("worker_status", [200, 409, 500])
def test_the_token_reaches_no_log_no_read_and_no_frame(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
    worker_status: int,
) -> None:
    worker = _Worker(status=worker_status)
    client, context = _app(config, settings, metadata_store, worker)

    with caplog.at_level(logging.DEBUG):
        client.get(ROUTE, headers=BOT)
        read = client.get(f"/environments/{ENV_ID}", headers=BOT)
        listing = client.get("/environments", headers=BOT)

    assert worker.requests, "the route never reached the worker"
    assert EDITOR_TOKEN not in caplog.text
    assert read.status_code == 200 and EDITOR_TOKEN not in read.text
    assert listing.status_code == 200 and EDITOR_TOKEN not in listing.text
    # A pushed frame — the fleet stream's and the env's own — is this projection, serialized whole.
    projected = context.store.get(ENV_ID)
    assert projected is not None
    assert EDITOR_TOKEN not in projected.model_dump_json(by_alias=True)
