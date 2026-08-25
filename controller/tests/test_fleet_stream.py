"""The fleet-wide client stream (slice 182, P1) — :class:`FleetStreamHub`.

The route-level assertions live in ``test_api.py`` and the feed's in ``test_events.py``; the
policies that only exist a layer down — nothing on connect, one subscription carrying every env,
coalescing per env, the departure frame — are here.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime
from typing import Any

from kubecoder_contracts import (
    Capabilities,
    ClaudeCodeCapability,
    CodeTunnelCapability,
    Endpoints,
    Environment,
    EnvMode,
    EnvStatus,
    GithubCapability,
    GithubLevel,
    SambaCapability,
    SshdCapability,
    Storage,
)
from kubecoder_controller.fleet_stream import FleetStreamHub

ENV_A = "pvginkel-da-abc"
ENV_B = "pvginkel-kc-def"


def _env(
    env_id: str = ENV_A, *, name: str | None = None, status: EnvStatus = EnvStatus.running
) -> Environment:
    return Environment(
        env_id=env_id,
        name=name,
        repo="pvginkel/DesignAssistant",
        profile="claude-dev",
        status=status,
        mode=EnvMode.normal,
        setup_running=False,
        capabilities=Capabilities(
            claude_code=ClaudeCodeCapability(session_state=None),
            code_tunnel=CodeTunnelCapability(enabled=True, auto_start=False, state="inactive"),
            github=GithubCapability(level=GithubLevel.rw),
            samba=SambaCapability(enabled=False),
            sshd=SshdCapability(enabled=False),
        ),
        endpoints=Endpoints(dns_name=f"{env_id}.home", load_balancer_ip=None),
        memory_limit="8Gi",
        storage=Storage(env_folder=f"/zpool-dev/{env_id}"),
        created_at=datetime(2026, 8, 24, 12, 0, tzinfo=UTC),
        updated_at=datetime(2026, 8, 24, 12, 0, tzinfo=UTC),
    )


def _kind(frame: bytes) -> str:
    head, _, _rest = frame.partition(b"\ndata: ")
    return head.removeprefix(b"event: ").decode()


def _payload(frame: bytes) -> dict[str, Any]:
    _head, sep, rest = frame.partition(b"\ndata: ")
    assert sep and frame.endswith(b"\n\n"), frame
    return json.loads(rest[:-2])


async def _quiet(stream: Any, seconds: float = 0.05) -> bool:
    """Whether ``stream`` writes nothing within ``seconds`` — how "no snapshot on connect" and
    "unchanged is suppressed" are observed, since both are the absence of a frame."""
    try:
        await asyncio.wait_for(anext(stream), seconds)
    except TimeoutError:
        return True
    return False


def test_a_subscriber_is_sent_nothing_on_connect() -> None:
    # Ruled: "Drop it — clients fetch on connect". The stream opens carrying nothing, so a client's
    # own GET /environments is its reconcile — even though the hub is holding state for the env.
    async def scenario() -> None:
        hub = FleetStreamHub(keepalive_seconds=5.0)
        hub.publish(ENV_A, _env())
        stream = await hub.open()
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_one_subscription_carries_every_environment() -> None:
    # The whole point of the fleet shape: one connection, every env's projection, each frame the
    # whole Environment rather than a poke or a delta.
    async def scenario() -> None:
        hub = FleetStreamHub(keepalive_seconds=5.0)
        stream = await hub.open()
        hub.publish(ENV_A, _env(ENV_A, status=EnvStatus.provisioning))
        hub.publish(ENV_B, _env(ENV_B))

        first, second = await anext(stream), await anext(stream)
        assert (_kind(first), _kind(second)) == ("state", "state")
        assert _payload(first)["envId"] == ENV_A
        assert _payload(first)["status"] == "provisioning"
        assert _payload(first)["repo"] == "pvginkel/DesignAssistant"
        assert _payload(second)["envId"] == ENV_B
        await stream.aclose()

    asyncio.run(scenario())


def test_frames_carry_no_identity() -> None:
    # Unidentified and never replayed: no `id:` line, so there is nothing for a client to resume
    # from and no cursor to keep. A client that missed frames holds its last state and refetches.
    async def scenario() -> None:
        hub = FleetStreamHub(keepalive_seconds=5.0)
        stream = await hub.open()
        hub.publish(ENV_A, _env())
        hub.forget(ENV_A)
        state, gone = await anext(stream), await anext(stream)
        assert b"id:" not in state and b"id:" not in gone
        await stream.aclose()

    asyncio.run(scenario())


def test_an_unchanged_projection_is_suppressed() -> None:
    # The hub's own change gate is a comparison over the WHOLE Environment it was handed — the
    # reconciler hands it every projection it derives, including the ones nothing moved on.
    async def scenario() -> None:
        hub = FleetStreamHub(keepalive_seconds=5.0)
        stream = await hub.open()
        hub.publish(ENV_A, _env(name="alpha"))
        assert _payload(await anext(stream))["name"] == "alpha"
        hub.publish(ENV_A, _env(name="alpha"))
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_departed_env_rides_a_gone_frame_once() -> None:
    # An env that is gone must say so, or a client holding state keeps a tombstone forever. The
    # frame carries the env-id and nothing else: the client already holds the rest. The second
    # vanish path to run for one teardown finds nothing left to forget, so the departure is one
    # frame rather than one per path.
    async def scenario() -> None:
        hub = FleetStreamHub(keepalive_seconds=5.0)
        hub.publish(ENV_A, _env())
        stream = await hub.open()
        hub.forget(ENV_A)

        gone = await anext(stream)
        assert _kind(gone) == "gone"
        assert _payload(gone) == {"envId": ENV_A}

        hub.forget(ENV_A)
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_re_created_env_is_announced_again_after_its_departure() -> None:
    # `forget` drops the gate's memory as well as sending the frame, so the same env-id coming back
    # is a change again rather than a suppressed repeat.
    async def scenario() -> None:
        hub = FleetStreamHub(keepalive_seconds=5.0)
        hub.publish(ENV_A, _env(status=EnvStatus.running))
        hub.forget(ENV_A)
        stream = await hub.open()
        hub.publish(ENV_A, _env(status=EnvStatus.running))
        frame = await anext(stream)
        assert _kind(frame) == "state" and _payload(frame)["status"] == "running"
        await stream.aclose()

    asyncio.run(scenario())


def test_a_subscriber_that_stops_draining_cannot_stall_the_publisher() -> None:
    # publish runs under the reconciler's global lock, so a client that stops reading must cost
    # nothing. The publisher runs on its own thread and the loop is blocked on the join — if
    # publish needed the loop, or waited on the subscriber, this would deadlock.
    async def scenario() -> None:
        hub = FleetStreamHub(keepalive_seconds=5.0)
        stream = await hub.open()

        def publisher() -> None:
            for i in range(50):
                hub.publish(ENV_A, _env(ENV_A, name=f"a{i}"))
                hub.publish(ENV_B, _env(ENV_B, name=f"b{i}"))

        thread = threading.Thread(target=publisher, name="publisher")
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive(), "publish blocked on a subscriber that was not draining"

        # Coalescing per env, latest-wins: the parked subscriber holds ONE pending value per env,
        # not a queue, and each is the whole state — so the skipped frames carried nothing it now
        # lacks. Two envs moved, so two frames come out.
        first, second = await anext(stream), await anext(stream)
        assert {_payload(first)["envId"]: _payload(first)["name"],
                _payload(second)["envId"]: _payload(second)["name"]} == {
            ENV_A: "a49",
            ENV_B: "b49",
        }
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_departure_coalesces_with_that_envs_pending_state() -> None:
    # Latest-wins is per env across BOTH frame kinds: an env that changed and then departed before
    # the subscriber drained is one departure, not a state frame for a state that no longer exists.
    async def scenario() -> None:
        hub = FleetStreamHub(keepalive_seconds=5.0)
        hub.publish(ENV_A, _env(status=EnvStatus.running))
        stream = await hub.open()
        hub.publish(ENV_A, _env(status=EnvStatus.stopping))
        hub.forget(ENV_A)

        frame = await anext(stream)
        assert _kind(frame) == "gone"
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_every_subscriber_gets_its_own_copy_and_a_departing_one_leaves_nothing() -> None:
    # Fan-out is per subscriber — the bot and a second client hold their own streams — and the last
    # one to leave takes its bookkeeping with it.
    async def scenario() -> None:
        hub = FleetStreamHub(keepalive_seconds=5.0)
        first, second = await hub.open(), await hub.open()
        hub.publish(ENV_A, _env(name="alpha"))
        assert _payload(await anext(first))["name"] == "alpha"
        assert _payload(await anext(second))["name"] == "alpha"
        assert len(hub._subs) == 2

        await first.aclose()
        hub.publish(ENV_A, _env(name="beta"))
        assert _payload(await anext(second))["name"] == "beta"
        await second.aclose()
        assert hub._subs == set()

    asyncio.run(scenario())


def test_an_idle_stream_keepalives_rather_than_going_silent() -> None:
    # The pod's nginx caps `location /` at a 660s read timeout, so a quiet stream still writes.
    async def scenario() -> None:
        hub = FleetStreamHub(keepalive_seconds=0.01)
        stream = await hub.open()
        assert await anext(stream) == b": keepalive\n\n"
        assert await anext(stream) == b": keepalive\n\n"
        await stream.aclose()

    asyncio.run(scenario())
