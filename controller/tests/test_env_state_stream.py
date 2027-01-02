"""The per-env pushed environment state (slice 164, P2) — :class:`EnvStateHub`.

The route-level assertions live in ``test_api.py``; the properties that only exist a layer down —
a subscriber joining mid-change, one that stops draining, one that departs — are here.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime
from typing import Any

from kubecoder_contracts import (
    Capabilities,
    CapacityExemptCapability,
    CodeTunnelCapability,
    DeclaredRepo,
    EditorCapability,
    EditorCapabilityState,
    Endpoints,
    Environment,
    EnvMode,
    EnvStatus,
    FleetAdminCapability,
    GithubCapability,
    GithubLevel,
    SambaCapability,
    SshdCapability,
    Storage,
)
from kubecoder_controller.env_state_stream import EnvStateHub

ENV_ID = "pvginkel-da-abc"


def _env(*, name: str | None = None, status: EnvStatus = EnvStatus.running) -> Environment:
    return Environment(
        env_id=ENV_ID,
        name=name,
        repo="pvginkel/DesignAssistant",
        repos=[
            DeclaredRepo(
                url="https://github.com/pvginkel/DesignAssistant.git",
                dir="/work/DesignAssistant",
                shared=False,
                ref=None,
            )
        ],
        profile="claude-dev",
        status=status,
        mode=EnvMode.normal,
        setup_running=False,
        capabilities=Capabilities(
            capacity_exempt=CapacityExemptCapability(enabled=False),
            code_tunnel=CodeTunnelCapability(enabled=True, auto_start=False, state="inactive"),
            editor=EditorCapability(
                state=EditorCapabilityState.none,
                address=None,
                base_path=f"/code/{ENV_ID}",
                opens=None,
            ),
            fleet_admin=FleetAdminCapability(enabled=False),
            github=GithubCapability(level=GithubLevel.rw),
            samba=SambaCapability(enabled=False),
            sshd=SshdCapability(enabled=False),
        ),
        endpoints=Endpoints(host=f"{ENV_ID}.home", dns_name=f"{ENV_ID}.home"),
        memory_limit="8Gi",
        storage=Storage(env_folder=f"/zpool-dev/{ENV_ID}"),
        created_at=datetime(2026, 8, 21, 12, 0, tzinfo=UTC),
        updated_at=datetime(2026, 8, 21, 12, 0, tzinfo=UTC),
        last_env_activity=None,
        managed_by=None,
    )


def _payload(frame: bytes) -> dict[str, Any]:
    assert frame.startswith(b"data: ") and frame.endswith(b"\n\n"), frame
    return json.loads(frame[len(b"data: ") : -2])


def _refuse(_env_id: str) -> Environment | None:
    raise AssertionError("the hub read the store when it already held a projection")


def test_the_connect_snapshot_is_the_last_published_projection() -> None:
    # The steady state: the reconciler has already handed the hub this env's projection, so a
    # connecting window is answered from it — no second observation of the cluster.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env(name="alpha"))
        frames = await hub.open(ENV_ID)
        assert frames is not None
        assert _payload(await anext(frames))["name"] == "alpha"
        await frames.aclose()

    asyncio.run(scenario())


def test_a_cold_connect_reads_the_store_and_remembers_it() -> None:
    # Before the watch's first sync no projection has reached the hub, so the snapshot comes from
    # the store — and is remembered, so re-publishing that same projection sends nothing.
    async def scenario() -> None:
        reads: list[str] = []

        def project(env_id: str) -> Environment | None:
            reads.append(env_id)
            return _env(name="alpha")

        hub = EnvStateHub(project, keepalive_seconds=0.01)
        frames = await hub.open(ENV_ID)
        assert frames is not None
        assert _payload(await anext(frames))["name"] == "alpha"
        assert reads == [ENV_ID]
        hub.publish(ENV_ID, _env(name="alpha"))
        assert await anext(frames) == b": keepalive\n\n"
        await frames.aclose()

    asyncio.run(scenario())


def test_an_unprojectable_env_registers_nothing() -> None:
    async def scenario() -> None:
        hub = EnvStateHub(lambda _env_id: None)
        assert await hub.open(ENV_ID) is None
        assert hub._subs == {}

    asyncio.run(scenario())


def test_a_change_after_connect_is_pushed_whole() -> None:
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env(status=EnvStatus.starting))
        frames = await hub.open(ENV_ID)
        assert frames is not None
        assert _payload(await anext(frames))["status"] == "starting"
        hub.publish(ENV_ID, _env(status=EnvStatus.running))
        pushed = _payload(await anext(frames))
        # The whole environment rides every frame, not a poke and not a delta.
        assert pushed["status"] == "running"
        assert pushed["envId"] == ENV_ID
        assert pushed["repo"] == "pvginkel/DesignAssistant"
        await frames.aclose()

    asyncio.run(scenario())


def test_a_field_outside_the_reconcilers_tracked_tuple_is_still_pushed() -> None:
    # The hub compares the WHOLE projection it was handed, so a field outside the reconciler's
    # tracked tuple (D166) — a display name, a port, a service — rides a frame whenever anything
    # drives a reconcile. Every mutating route reaches a
    # reconcile (slice 173 gave the rename and repo-cleanup routes the one they used to skip), so
    # such a field reaches this gate as the change lands.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env(name="alpha"))
        frames = await hub.open(ENV_ID)
        assert frames is not None
        await anext(frames)
        hub.publish(ENV_ID, _env(name="beta"))
        assert _payload(await anext(frames))["name"] == "beta"
        await frames.aclose()

    asyncio.run(scenario())


def test_a_subscriber_that_stops_draining_cannot_stall_the_publisher() -> None:
    # V16's blast radius: publish is called under the reconciler's lock, so a window that stops
    # reading must cost nothing. The publisher runs on its own thread and the loop is blocked on
    # the join — if publish needed the loop, or waited on the subscriber, this would deadlock.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env(name="alpha"))
        frames = await hub.open(ENV_ID)
        assert frames is not None
        await anext(frames)

        def publisher() -> None:
            for i in range(50):
                hub.publish(ENV_ID, _env(name=f"n{i}"))

        thread = threading.Thread(target=publisher, name="publisher")
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive(), "publish blocked on a subscriber that was not draining"

        # Coalescing, not queueing: the parked subscriber holds the LATEST state, and each frame
        # is the whole state, so the skipped ones carried nothing it now lacks.
        assert _payload(await anext(frames))["name"] == "n49"
        await frames.aclose()

    asyncio.run(scenario())


def test_a_departing_subscriber_leaves_nothing_behind() -> None:
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env())
        frames = await hub.open(ENV_ID)
        assert frames is not None
        await anext(frames)
        assert hub._subs[ENV_ID]
        await frames.aclose()
        assert hub._subs == {}

    asyncio.run(scenario())


def test_several_windows_on_one_env_each_get_their_own_stream() -> None:
    # A pod holds more than one window, and `kc` is a third in-pod client: fan-out is per
    # subscriber, and one leaving does not disturb the rest.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env(name="alpha"))
        first = await hub.open(ENV_ID)
        second = await hub.open(ENV_ID)
        assert first is not None and second is not None
        assert _payload(await anext(first))["name"] == "alpha"
        assert _payload(await anext(second))["name"] == "alpha"

        hub.publish(ENV_ID, _env(name="beta"))
        assert _payload(await anext(first))["name"] == "beta"
        await first.aclose()

        hub.publish(ENV_ID, _env(name="gamma"))
        # `second` never drained "beta", so its slot coalesced to the latest state — the only one
        # it needs, since every frame is whole.
        assert _payload(await anext(second))["name"] == "gamma"
        await second.aclose()
        assert hub._subs == {}

    asyncio.run(scenario())


def test_an_idle_stream_keepalives_rather_than_going_silent() -> None:
    # The pod's nginx caps `location /` at a 65-minute read timeout, so a quiet stream still writes.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse, keepalive_seconds=0.01)
        hub.publish(ENV_ID, _env())
        frames = await hub.open(ENV_ID)
        assert frames is not None
        await anext(frames)
        assert await anext(frames) == b": keepalive\n\n"
        assert await anext(frames) == b": keepalive\n\n"
        await frames.aclose()

    asyncio.run(scenario())


def test_a_forgotten_env_is_no_longer_served_as_a_snapshot() -> None:
    async def scenario() -> None:
        reads: list[str] = []

        def project(env_id: str) -> Environment | None:
            reads.append(env_id)
            return None

        hub = EnvStateHub(project)
        hub.publish(ENV_ID, _env())
        hub.forget(ENV_ID)
        assert await hub.open(ENV_ID) is None
        assert reads == [ENV_ID]

    asyncio.run(scenario())
