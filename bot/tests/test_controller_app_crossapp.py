"""CN-08 — surface-① cross-app drift test, hosted in the bot.

Drives the bot's **real** :class:`~kubecoder_bot.controller_client.ControllerClient` against the
**real** controller FastAPI app in-process (both members of one uv workspace), over an httpx
``ASGITransport``. Every ``ControllerClient`` method is exercised so its surface-① route + HTTP
method + status is asserted against the actual handler — a one-sided route/method/status rename on
either side fails here, which ``test_controller_client.py`` (which mocks the transport) structurally
cannot catch. That client-side request-shaping + error-translation coverage stays in full; this test
is purely additive.

The controller ships :func:`kubecoder_controller.testing.build_controller_app` in ``src`` for
exactly this: Mode B (``root=tmp_path``) synthesizes store + config + settings carrying the named
surface-① clients, of which the ``bot`` client's credential is ``test-token`` — the bearer this test
presents. The worker-proxied methods (tunnel + sessions) reach the worker over surface ③, which is
absent in-process, so their controller service methods are stubbed at ``built.context`` — the same
targeted seam the controller's own api tests use (never a new fake class). The launch-folder list is
no proxy: the controller computes it off the share with real git, so it runs unstubbed.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import httpx
import pytest

from kubecoder_bot.controller_client import ControllerClient, ControllerError
from kubecoder_contracts import (
    ClientSource,
    CreateEnvironmentTimerRequest,
    EnvStatus,
    RepoItem,
    SessionOpResult,
    SessionStartRequest,
    SessionState,
    TunnelState,
    TunnelStatus,
)
from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.live import LivePod
from kubecoder_controller.metadata import EnvOp
from kubecoder_controller.testing import (
    SAMPLE_CONFIG,
    SAMPLE_MANIFEST,
    build_controller_app,
    git_checkout,
    write_env,
)

BASE = "http://testserver"
TOKEN = "test-token"
ENV_ID = "pvginkel-da-abc"
REPO = "pvginkel/DesignAssistant"


def _drive(built, body, *, statuses: list[int] | None = None):
    """Run ``body(client)`` with the bot's real ControllerClient wrapping the real controller app
    in-process (httpx ASGITransport). Mirrors the async driving style of test_controller_client.

    ``statuses`` collects each response's HTTP status code: the client returns the parsed body
    only, so a hook is the one way to pin which code the handler chose (stop/kill answer 200 or
    202 off the derived status — app.py)."""

    async def _main():
        hooks: dict[str, list] = {}
        if statuses is not None:

            async def _record(response: httpx.Response) -> None:
                statuses.append(response.status_code)

            hooks["response"] = [_record]
        transport = httpx.ASGITransport(app=built.app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE, event_hooks=hooks) as http:
            client = ControllerClient(http, BASE, TOKEN)
            return await body(client)

    return asyncio.run(_main())


def _live_pod(built) -> None:
    """Make the env read as running: the projection takes the pod from the ``LiveCache``, never
    from k8s (store.py), which is why the derived answer survives the pod delete the route
    issues — the same seeding the controller's own service tests use."""
    built.context.cache.set_pod(
        ENV_ID, LivePod(phase="Running", ready=True, node_name="srvk8s4", pod_ip="10.0.0.1")
    )


# --- environments -----------------------------------------------------------------------


def test_list_environments_round_trip(tmp_path: Path) -> None:
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, manifest=SAMPLE_MANIFEST)
    fleet = _drive(built, lambda c: c.list_environments())
    assert [e.repo for e in fleet.items] == [REPO]
    # nothing faulted, so the second class is empty — the shape the bot's seed subtracts
    assert fleet.unprojectable == []
    # the status filter is a real query param the handler honours (a stopped filter excludes it)
    stopped = _drive(built, lambda c: c.list_environments(status=EnvStatus.stopped))
    assert stopped.items == []


def test_list_environments_carries_the_unprojectable_class(tmp_path: Path) -> None:
    # #778: a one-shot read fault leaves the env named beside `items` rather than dropped, and the
    # bot's seed subtracts that class from its departure diff — so the field has to survive the
    # real handler and the real client both, which is what this file exists to pin.
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, manifest=SAMPLE_MANIFEST)
    path = built.metadata_store.metadata_path(ENV_ID)
    path.chmod(0o000)
    try:
        fleet = _drive(built, lambda c: c.list_environments())
    finally:
        path.chmod(0o600)
    assert fleet.items == []
    assert fleet.unprojectable == [ENV_ID]


def test_get_environment_round_trip(tmp_path: Path) -> None:
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, manifest=SAMPLE_MANIFEST)
    env = _drive(built, lambda c: c.get_environment(ENV_ID))
    assert env.env_id == ENV_ID and env.repo == REPO


def test_create_environment_round_trip(tmp_path: Path) -> None:
    # POST /environments → 202; the whitelisted namespace pvginkel is admitted and the async
    # bring-up runs inline against the in-memory k8s fake.
    built = build_controller_app(root=tmp_path)
    env = _drive(built, lambda c: c.create_environment("pvginkel/NewThing"))
    assert env.repo == "pvginkel/NewThing"
    assert env.status == EnvStatus.provisioning


def test_stop_environment_round_trip(tmp_path: Path) -> None:
    # An already-stopped env (op=stop, no pod) → 200 stopped — a clean 2xx with an Environment body.
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    codes: list[int] = []
    env = _drive(built, lambda c: c.stop_environment(ENV_ID), statuses=codes)
    assert env.status == EnvStatus.stopped
    assert codes == [200]


def test_stop_environment_running_pod_round_trip(tmp_path: Path) -> None:
    # The running-pod half: op=stop + a pod still cached → stopping, which earns the 202. This is
    # the canned answer FakeController.stop_environment gives the bot's handler suite
    # (bot/tests/conftest.py), asserted here against the real handler.
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, manifest=SAMPLE_MANIFEST)
    _live_pod(built)
    codes: list[int] = []
    env = _drive(built, lambda c: c.stop_environment(ENV_ID), statuses=codes)
    assert env.status == EnvStatus.stopping
    assert codes == [202]


def test_kill_environment_round_trip(tmp_path: Path) -> None:
    # A pod-less env → idempotent 200 no-op (stopped) — a clean 2xx round-trip through the route.
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    codes: list[int] = []
    env = _drive(built, lambda c: c.kill_environment(ENV_ID), statuses=codes)
    assert env.status == EnvStatus.stopped
    assert codes == [200]


def test_kill_environment_running_pod_round_trip(tmp_path: Path) -> None:
    # Kill's running-pod half mirrors stop's: the force-deleted pod is still cached, so the env
    # reads stopping → 202 — FakeController.kill_environment's canned answer, pinned.
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, manifest=SAMPLE_MANIFEST)
    _live_pod(built)
    codes: list[int] = []
    env = _drive(built, lambda c: c.kill_environment(ENV_ID), statuses=codes)
    assert env.status == EnvStatus.stopping
    assert codes == [202]


def test_start_environment_round_trip(tmp_path: Path) -> None:
    # A stopped env → 202 starting, the pod recreated inline.
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    codes: list[int] = []
    env = _drive(built, lambda c: c.start_environment(ENV_ID), statuses=codes)
    assert env.status == EnvStatus.starting
    assert codes == [202]


def test_start_environment_running_pod_round_trip(tmp_path: Path) -> None:
    # Start's already-there half: a ready pod cached → running, so the service returns the env
    # unchanged and the route answers 200. Stop and kill reach their 200 arm through the
    # *absence* of a pod; start's needs one present and ready.
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, manifest=SAMPLE_MANIFEST)
    _live_pod(built)
    codes: list[int] = []
    env = _drive(built, lambda c: c.start_environment(ENV_ID), statuses=codes)
    assert env.status == EnvStatus.running
    assert codes == [200]


def test_reset_environment_round_trip(tmp_path: Path) -> None:
    # A stopped env → 202 starting (bring-up against a wiped work/).
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    env = _drive(built, lambda c: c.reset_environment(ENV_ID))
    assert env.status == EnvStatus.starting


def test_rename_environment_round_trip(tmp_path: Path) -> None:
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, manifest=SAMPLE_MANIFEST)
    env = _drive(built, lambda c: c.rename_environment(ENV_ID, "My Env"))
    assert env.name == "My Env"
    # Rename re-projects through derive_status on every call and the bot renders the returned
    # status as the card's header word (render.py), so status is part of this round trip: op=create
    # with no pod derives provisioning, not the running FakeController.rename_environment cans.
    assert env.status == EnvStatus.provisioning


def test_delete_environment_round_trip(tmp_path: Path) -> None:
    # A present env → 202 deleting (teardown runs inline); the client returns the Environment body.
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, manifest=SAMPLE_MANIFEST)
    env = _drive(built, lambda c: c.delete_environment(ENV_ID))
    assert env is not None and env.status == EnvStatus.deleting


def test_restart_environment_refusal_status_round_trip(tmp_path: Path) -> None:
    # restart's clean 2xx requires a composed running pod (worker-independent but heavy); the
    # documented refusal is achievable and just as decisive for drift: a known env with no pod →
    # 409 conflict. A route/method rename would surface as 404/405 (or a synthesized `internal`
    # from the fallback), never this 409.
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, manifest=SAMPLE_MANIFEST)
    try:
        _drive(built, lambda c: c.restart_environment(ENV_ID))
        raise AssertionError("expected ControllerError (409 conflict — env not running)")
    except ControllerError as exc:
        assert exc.status == 409
        assert exc.problem.type == "conflict"


# --- code-tunnel (worker-proxied — service stubbed at built.context) ---------------------


def test_start_tunnel_round_trip(tmp_path: Path) -> None:
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, manifest=SAMPLE_MANIFEST)

    async def _start(_env_id: str) -> TunnelStatus:
        return TunnelStatus(state=TunnelState.active, url="vscode://vscode-remote/tunnel+abc/work")

    built.context.tunnel_service.start = _start
    status = _drive(built, lambda c: c.start_tunnel(ENV_ID))
    assert status.state == TunnelState.active
    # the route rewrites the raw vscode:// deep link to the surfaced https link (D089)
    assert status.url is not None and status.url.startswith("https://")


# --- sessions ---------------------------------------------------------------------------


def test_list_session_cwds_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The controller's own answer, off a real checkout on the temp share: git runs with the host's
    # global and system config kept out.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, manifest=SAMPLE_MANIFEST)
    checkout = built.metadata_store.env_dir(ENV_ID) / "work" / "DesignAssistant"
    git_checkout(checkout, commit=["CLAUDE.md", "docs/CLAUDE.md"])

    cwds = _drive(built, lambda c: c.list_session_cwds(ENV_ID))
    assert cwds == ["DesignAssistant", "DesignAssistant/docs"]


# --- worker-proxied sessions (service stubbed at built.context) ----------------------------


def test_start_session_round_trip(tmp_path: Path) -> None:
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, manifest=SAMPLE_MANIFEST)
    seen: dict[str, SessionStartRequest | None] = {}

    async def _start(_env_id: str, request: SessionStartRequest | None = None) -> SessionOpResult:
        seen["request"] = request
        return SessionOpResult(name="claude-2", state=SessionState.running, session_id="8c1f")

    built.context.session_service.start = _start
    result = _drive(built, lambda c: c.start_session(ENV_ID, cwd="DesignAssistant/docs"))
    assert result.name == "claude-2" and result.session_id == "8c1f"
    # the chosen cwd forwards verbatim through the route to the service; the bot seeds no first
    # instruction, so the parsed body carries none
    assert seen["request"] == SessionStartRequest(cwd="DesignAssistant/docs")


def test_stop_session_round_trip(tmp_path: Path) -> None:
    built = build_controller_app(root=tmp_path)
    write_env(built.metadata_store, ENV_ID, REPO, manifest=SAMPLE_MANIFEST)
    seen: dict[str, str] = {}

    async def _stop(_env_id: str, name: str) -> None:
        seen["name"] = name

    built.context.session_service.stop = _stop
    assert _drive(built, lambda c: c.stop_session(ENV_ID, "claude-2")) is None  # 204 → None
    assert seen["name"] == "claude-2"


# --- clients (187) ----------------------------------------------------------------------


def test_list_clients_round_trip(tmp_path: Path) -> None:
    # Both halves come back over the real route: the two chart-provisioned clients the sample
    # settings carry, plus the record minted into the store — each saying which it is, which is
    # what the clients screen offers or withholds its Revoke on.
    built = build_controller_app(root=tmp_path)
    built.context.client_credentials.issue("vscode-laptop")
    clients = _drive(built, lambda c: c.list_clients())
    assert ("bot", ClientSource.static) in [(c.name, c.source) for c in clients]
    assert ("vscode-laptop", ClientSource.minted) in [(c.name, c.source) for c in clients]


def test_revoke_client_round_trip(tmp_path: Path) -> None:
    # DELETE /clients/{name} → 204 with no body, and the record is gone from the store — the
    # revocation the screen's confirm performs, taking effect with no controller restart.
    built = build_controller_app(root=tmp_path)
    built.context.client_credentials.issue("vscode-laptop")
    codes: list[int] = []
    assert _drive(built, lambda c: c.revoke_client("vscode-laptop"), statuses=codes) is None
    assert codes == [204]
    assert "vscode-laptop" not in built.context.client_credentials.names


# --- timers (228) -----------------------------------------------------------------------
#
# The bot's two timer calls. It lists none — it holds every timer off the fleet stream — so the
# timer the calls act on is created through the controller's own service, as a route would.


def _timer(built) -> str:
    spec = CreateEnvironmentTimerRequest(title="Nightly triage", prompt="Triage.", cron="0 3 * * *")
    return built.context.timers.create(REPO, spec).timer_id


def test_delete_timer_round_trip(tmp_path: Path) -> None:
    # DELETE /timers/{id} → 204 with no body, and the timer is gone; an unknown id is the 404 the
    # client raises rather than reading as done.
    built = build_controller_app(root=tmp_path)
    timer_id = _timer(built)
    codes: list[int] = []
    assert _drive(built, lambda c: c.delete_timer(timer_id), statuses=codes) is None
    assert codes == [204]
    assert built.context.timers.list(None) == []
    try:
        _drive(built, lambda c: c.delete_timer(timer_id))
        raise AssertionError("expected ControllerError — a deleted timer is not found")
    except ControllerError as exc:
        assert (exc.status, exc.problem.type) == (404, "not-found")


def test_run_timer_round_trip(tmp_path: Path) -> None:
    # POST /timers/{id}/run → 202 answering the timer with its run set; asked again while that run
    # is in flight — in-process no boot pass runs, so it stays in flight — the 409 the bot renders
    # as its refusal. Both calls share one loop: the run parks on it.
    built = build_controller_app(root=tmp_path)
    timer_id = _timer(built)

    async def body(client: ControllerClient):
        ran = await client.run_timer(timer_id)
        try:
            await client.run_timer(timer_id)
        except ControllerError as exc:
            return ran, exc
        raise AssertionError("expected ControllerError — a run is in flight")

    codes: list[int] = []
    ran, refused = _drive(built, body, statuses=codes)
    assert codes == [202, 409]
    assert ran.timer_id == timer_id and ran.running is not None
    assert (refused.status, refused.problem.type) == (409, "conflict")


def test_approve_enrollment_round_trip(tmp_path: Path) -> None:
    # The guarded approval over the real route: it mints the credential for the parked request's
    # name, so the store holds the record afterwards — and answering the same request again finds
    # it no longer pending, which the client reports as False rather than raising.
    built = build_controller_app(root=tmp_path)
    request = built.context.enrollments.park("vscode-laptop", replaces_existing=False)
    codes: list[int] = []
    approved = _drive(built, lambda c: c.approve_enrollment(request.request_id), statuses=codes)
    assert approved is True
    assert codes == [204]
    assert "vscode-laptop" in built.context.client_credentials.names
    assert _drive(built, lambda c: c.approve_enrollment(request.request_id)) is False


def test_deny_enrollment_round_trip(tmp_path: Path) -> None:
    # The other answer: the request is resolved and nothing is minted.
    built = build_controller_app(root=tmp_path)
    request = built.context.enrollments.park("vscode-laptop", replaces_existing=False)
    assert _drive(built, lambda c: c.deny_enrollment(request.request_id)) is True
    assert "vscode-laptop" not in built.context.client_credentials.names
    assert _drive(built, lambda c: c.deny_enrollment(request.request_id)) is False


# --- repos + capacity -------------------------------------------------------------------


def test_recent_repos_round_trip(tmp_path: Path) -> None:
    built = build_controller_app(root=tmp_path)
    built.metadata_store.record_recent(REPO)
    recents = _drive(built, lambda c: c.recent_repos())
    assert [r.repo for r in recents] == [REPO]


def test_search_repos_round_trip(tmp_path: Path) -> None:
    built = build_controller_app(
        root=tmp_path,
        repo_items=[RepoItem(repo=REPO, namespace="pvginkel", name="DesignAssistant")],
    )
    items = _drive(built, lambda c: c.search_repos("designassistant"))
    assert [i.repo for i in items] == [REPO]
    assert items[0].distance == 0


def test_address_round_trip(tmp_path: Path) -> None:
    config = ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "externalBaseUrl": "https://kc.example.com"}
    )
    built = build_controller_app(root=tmp_path, config=config)
    address = _drive(built, lambda c: c.address())
    assert address.base_url == "https://kc.example.com"
    assert address.manual_url == "https://kc.example.com/help/"


def test_capacity_round_trip(tmp_path: Path) -> None:
    built = build_controller_app(root=tmp_path)
    view = _drive(built, lambda c: c.capacity())
    assert view.node == "srvk8s4"
    assert view.used_memory == "2Gi"  # the default fake's whole-node sample survives the wire
    assert view.committed_memory == "0"  # no env pods in the default fake cluster
