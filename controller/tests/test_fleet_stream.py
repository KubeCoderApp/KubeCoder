"""The fleet-wide client stream (slice 182) — :class:`FleetStreamHub`.

The route-level assertions live in ``test_api.py`` and the feed's in ``test_change_reconciler.py``;
the policies that only exist a layer down — nothing on connect, one subscription carrying every env,
coalescing per env, the departure frame, the notification channel's opposite policy (identified,
ordered, replayed from a controller-held cursor), the enrollment channel's third one (not
env-keyed, seeded on connect from what is still parked), the session channel's fourth (env-keyed
and coalescing like the state one, seeded on connect like the enrollment one) and the timer
channel's fifth (keyed by timer id, fed the whole set and seeded with it) and the usage channel's
sixth (one latest-wins slot, seeded from the poll's current reading) — are here.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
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
    SessionMode,
    SessionView,
    SshdCapability,
    Storage,
    Timer,
    UsageReading,
    UsageStaleReason,
    UsageWindow,
    UsageWindowName,
)
from kubecoder_controller.client_credentials import IssuedCredential
from kubecoder_controller.client_enrollment import PendingEnrollments
from kubecoder_controller.fleet_stream import FleetStreamHub
from kubecoder_controller.notification_cursors import NotificationCursorStore
from kubecoder_controller.testing import session_view
from kubecoder_controller.usage import NO_READING_YET

ENV_A = "pvginkel-da-abc"
ENV_B = "pvginkel-kc-def"
BOT = "bot"


def _hub(tmp_path: Path, *, keepalive_seconds: float = 5.0, log_limit: int = 256) -> FleetStreamHub:
    """A hub whose cursors land on a throwaway share root — the production wiring, with the share
    the composition roots hand it (context.py)."""
    return FleetStreamHub(
        NotificationCursorStore(tmp_path), keepalive_seconds=keepalive_seconds, log_limit=log_limit
    )


def _env(
    env_id: str = ENV_A, *, name: str | None = None, status: EnvStatus = EnvStatus.running
) -> Environment:
    return Environment(
        env_id=env_id,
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
                base_path=f"/code/{env_id}",
                opens=None,
            ),
            fleet_admin=FleetAdminCapability(enabled=False),
            github=GithubCapability(level=GithubLevel.rw),
            samba=SambaCapability(enabled=False),
            sshd=SshdCapability(enabled=False),
        ),
        endpoints=Endpoints(dns_name=f"{env_id}.home", load_balancer_ip=None),
        memory_limit="8Gi",
        storage=Storage(env_folder=f"/zpool-dev/{env_id}"),
        created_at=datetime(2026, 8, 24, 12, 0, tzinfo=UTC),
        updated_at=datetime(2026, 8, 24, 12, 0, tzinfo=UTC),
        last_env_activity=None,
        managed_by=None,
    )


def _fields(frame: bytes) -> dict[str, str]:
    """An SSE frame's fields, by name — `event`, `data` and, on a notification frame, `id`."""
    assert frame.endswith(b"\n\n"), frame
    return dict(line.split(": ", 1) for line in frame[:-2].decode().splitlines())


def _kind(frame: bytes) -> str:
    return _fields(frame)["event"]


def _payload(frame: bytes) -> dict[str, Any]:
    return json.loads(_fields(frame)["data"])


async def _quiet(stream: Any, seconds: float = 0.05) -> bool:
    """Whether ``stream`` writes nothing within ``seconds`` — how "no snapshot on connect" and
    "unchanged is suppressed" are observed, since both are the absence of a frame.

    The timeout cancels the pending ``__anext__``, which ends the generator: a stream checked this
    way is finished, so this is the LAST thing a scenario asks of it."""
    try:
        await asyncio.wait_for(anext(stream), seconds)
    except TimeoutError:
        return True
    return False


def test_a_subscriber_is_sent_nothing_on_connect(tmp_path: Path) -> None:
    # Ruled: "Drop it — clients fetch on connect". The stream opens carrying nothing, so a client's
    # own GET /environments is its reconcile — even though the hub is holding state for the env.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.publish(ENV_A, _env())
        stream = await hub.open(BOT)
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_one_subscription_carries_every_environment(tmp_path: Path) -> None:
    # The whole point of the fleet shape: one connection, every env's projection, each frame the
    # whole Environment rather than a poke or a delta.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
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


def test_state_frames_carry_no_identity(tmp_path: Path) -> None:
    # Unidentified and never replayed: no `id:` line on either state-channel frame, so there is
    # nothing for a client to resume from and no cursor to keep. A client that missed frames holds
    # its last state and refetches. Only the notification frame is identified (below).
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
        hub.publish(ENV_A, _env())
        hub.forget(ENV_A)
        state, gone = await anext(stream), await anext(stream)
        assert b"id:" not in state and b"id:" not in gone
        await stream.aclose()

    asyncio.run(scenario())


def test_an_unchanged_projection_is_suppressed(tmp_path: Path) -> None:
    # The hub's own change gate is a comparison over the WHOLE Environment it was handed — the
    # reconciler hands it every projection it derives, including the ones nothing moved on.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
        hub.publish(ENV_A, _env(name="alpha"))
        assert _payload(await anext(stream))["name"] == "alpha"
        hub.publish(ENV_A, _env(name="alpha"))
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_an_editor_state_change_rides_a_frame_of_its_own(tmp_path: Path) -> None:
    # The editor's entry is part of the compared projection, so a move of its state alone — the
    # worker's status-changed poke re-pulled and reconciled — reaches the stream at once.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
        hub.publish(ENV_A, _env())
        assert _payload(await anext(stream))["capabilities"]["editor"]["state"] == "none"
        running = _env()
        running.capabilities.editor = EditorCapability(
            state=EditorCapabilityState.running,
            address="10.42.3.17:44558",
            base_path=f"/code/{ENV_A}",
            opens="/work/DesignAssistant",
        )
        hub.publish(ENV_A, running)
        assert _payload(await anext(stream))["capabilities"]["editor"] == {
            "state": "running",
            "address": "10.42.3.17:44558",
            "basePath": f"/code/{ENV_A}",
            "opens": "/work/DesignAssistant",
        }
        await stream.aclose()

    asyncio.run(scenario())


def test_a_departed_env_rides_a_gone_frame_once(tmp_path: Path) -> None:
    # An env that is gone must say so, or a client holding state keeps a tombstone forever. The
    # frame carries the env-id and nothing else: the client already holds the rest. The second
    # vanish path to run for one teardown finds nothing left to forget, so the departure is one
    # frame rather than one per path.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.publish(ENV_A, _env())
        stream = await hub.open(BOT)
        hub.forget(ENV_A)

        gone = await anext(stream)
        assert _kind(gone) == "gone"
        assert _payload(gone) == {"envId": ENV_A}

        hub.forget(ENV_A)
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_re_created_env_is_announced_again_after_its_departure(tmp_path: Path) -> None:
    # `forget` drops the gate's memory as well as sending the frame, so the same env-id coming back
    # is a change again rather than a suppressed repeat.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.publish(ENV_A, _env(status=EnvStatus.running))
        hub.forget(ENV_A)
        stream = await hub.open(BOT)
        hub.publish(ENV_A, _env(status=EnvStatus.running))
        frame = await anext(stream)
        assert _kind(frame) == "state" and _payload(frame)["status"] == "running"
        await stream.aclose()

    asyncio.run(scenario())


def test_a_subscriber_that_stops_draining_cannot_stall_the_publisher(tmp_path: Path) -> None:
    # publish runs under the reconciler's global lock, so a client that stops reading must cost
    # nothing. The publisher runs on its own thread and the loop is blocked on the join — if
    # publish needed the loop, or waited on the subscriber, this would deadlock.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)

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
        assert {
            _payload(first)["envId"]: _payload(first)["name"],
            _payload(second)["envId"]: _payload(second)["name"],
        } == {
            ENV_A: "a49",
            ENV_B: "b49",
        }
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_departure_coalesces_with_that_envs_pending_state(tmp_path: Path) -> None:
    # Latest-wins is per env across BOTH frame kinds: an env that changed and then departed before
    # the subscriber drained is one departure, not a state frame for a state that no longer exists.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.publish(ENV_A, _env(status=EnvStatus.running))
        stream = await hub.open(BOT)
        hub.publish(ENV_A, _env(status=EnvStatus.stopping))
        hub.forget(ENV_A)

        frame = await anext(stream)
        assert _kind(frame) == "gone"
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_every_subscriber_gets_its_own_copy_and_a_departing_one_leaves_nothing(
    tmp_path: Path,
) -> None:
    # Fan-out is per subscriber — the bot and a second client hold their own streams — and the last
    # one to leave takes its bookkeeping with it.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        first, second = await hub.open(BOT), await hub.open("mcp")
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


def test_an_idle_stream_keepalives_rather_than_going_silent(tmp_path: Path) -> None:
    # The pod's nginx caps `location /` at a 65-minute read timeout, so a quiet stream still writes.
    async def scenario() -> None:
        hub = _hub(tmp_path, keepalive_seconds=0.01)
        stream = await hub.open(BOT)
        assert await anext(stream) == b": keepalive\n\n"
        assert await anext(stream) == b": keepalive\n\n"
        await stream.aclose()

    asyncio.run(scenario())


# --- the notification channel and its controller-held cursor -----------------------------


def test_notifications_ride_the_same_subscription_identified_and_ordered(tmp_path: Path) -> None:
    # The second kind of frame, under the opposite policy: identified (the only kind carrying an
    # `id:`), ordered, and NOT coalesced — two messages for one env are two frames, because a
    # message a client did not see is a message no later fetch can hand it.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
        hub.publish(ENV_A, _env())
        hub.publish_notification(ENV_A, "first")
        hub.publish_notification(ENV_A, "second <b>bold</b>")

        state, first, second = [await anext(stream) for _ in range(3)]
        assert _kind(state) == "state" and "id" not in _fields(state)
        assert (_kind(first), _kind(second)) == ("notification", "notification")
        assert (_fields(first)["id"], _fields(second)["id"]) == ("1", "2")
        # The payload is the fact and nothing else: no environment, no display name.
        assert _payload(first) == {"envId": ENV_A, "message": "first"}
        assert _payload(second) == {"envId": ENV_A, "message": "second <b>bold</b>"}
        await stream.aclose()

    asyncio.run(scenario())


def test_publishing_a_notification_never_waits_on_a_subscriber(tmp_path: Path) -> None:
    # Like `publish`: the producer runs on its own thread while the loop is blocked on the join, so
    # a client that is not draining costs an append and nothing more. What comes out afterwards is
    # every message in order — the notification channel has no latest-wins slot to collapse into.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)

        def publisher() -> None:
            for i in range(50):
                hub.publish_notification(ENV_A, f"n{i}")

        thread = threading.Thread(target=publisher, name="notifier")
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive(), "publish_notification blocked on a parked subscriber"

        seen = [_payload(await anext(stream))["message"] for _ in range(50)]
        assert seen == [f"n{i}" for i in range(50)]
        await stream.aclose()

    asyncio.run(scenario())


def test_a_client_with_no_cursor_starts_at_the_head(tmp_path: Path) -> None:
    # Degrade case 1: a brand-new client is not owed notifications emitted before it existed. What
    # comes out is the message published after it attached, and only that one.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.publish_notification(ENV_A, "before you existed")
        stream = await hub.open(BOT)
        hub.publish_notification(ENV_A, "after")

        frame = await anext(stream)
        assert _payload(frame)["message"] == "after"
        assert await _quiet(stream)

    asyncio.run(scenario())


def test_a_cursor_ahead_of_the_log_starts_at_the_head(tmp_path: Path) -> None:
    # Degrade case 2 — the normal state after a CONTROLLER restart: the log is in-memory and resets,
    # the cursor on the share does not. The connect succeeds and the client resumes on the new ids
    # rather than being refused or replayed from a position that no longer means anything.
    async def scenario() -> None:
        NotificationCursorStore(tmp_path).record(BOT, 5_000)
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
        hub.publish_notification(ENV_A, "post-restart")

        # Ids restart with the process, so an unclamped cursor would swallow this frame forever.
        frame = await anext(stream)
        assert _fields(frame)["id"] == "1"
        assert _payload(frame)["message"] == "post-restart"
        assert await _quiet(stream)

    asyncio.run(scenario())


def test_a_cursor_that_fell_off_the_back_is_handed_what_is_left(tmp_path: Path) -> None:
    # Degrade case 3: the bound dropped entries this client had not been sent. It connects and gets
    # what the log still holds — the dropped ones are gone, which is the accepted loss.
    async def scenario() -> None:
        hub = _hub(tmp_path, log_limit=3)
        for i in range(1, 6):
            hub.publish_notification(ENV_A, f"n{i}")
        NotificationCursorStore(tmp_path).record(BOT, 1)

        stream = await hub.open(BOT)
        frames = [await anext(stream) for _ in range(3)]
        assert [_fields(f)["id"] for f in frames] == ["3", "4", "5"]
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_notification_emitted_while_the_client_was_away_is_delivered_once(tmp_path: Path) -> None:
    # The point of the whole channel: a message emitted while the bot is restarting reaches it
    # afterwards — and reaches it once. The cursor is the controller's, on the share, so the client
    # supplies nothing on reconnect.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
        hub.publish_notification(ENV_A, "while connected")
        assert _payload(await anext(stream))["message"] == "while connected"
        await stream.aclose()

        hub.publish_notification(ENV_A, "while away")
        hub.publish_notification(ENV_B, "while away too")

        reconnected = await hub.open(BOT)
        missed = [await anext(reconnected) for _ in range(2)]
        assert [_payload(f)["message"] for f in missed] == ["while away", "while away too"]
        assert await _quiet(reconnected)
        await reconnected.aclose()

        # A third connect is owed nothing: the position advanced as the frames went out.
        again = await hub.open(BOT)
        assert await _quiet(again)
        await again.aclose()
        assert NotificationCursorStore(tmp_path).read(BOT) == 3

    asyncio.run(scenario())


def test_each_client_holds_its_own_position(tmp_path: Path) -> None:
    # The cursor is keyed by the client principal, so one client draining the log does not move
    # another's position — and a client that has never connected is not handed the backlog.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        bot = await hub.open(BOT)
        hub.publish_notification(ENV_A, "one")
        assert _payload(await anext(bot))["message"] == "one"
        await bot.aclose()

        mcp = await hub.open("mcp")
        assert await _quiet(mcp)
        await mcp.aclose()

        cursors = NotificationCursorStore(tmp_path)
        assert cursors.read(BOT) == 1
        assert cursors.read("mcp") is None

    asyncio.run(scenario())


# --- the enrollment channel and its connect seed (slice 187) -----------------------------


def _enrolling_hub(
    tmp_path: Path, enrollments: PendingEnrollments, *, keepalive_seconds: float = 5.0
) -> FleetStreamHub:
    """The hub as both composition roots wire it (context.py, testing.py): the connect seed reads
    the same pending set the enrollment routes park into."""
    hub = _hub(tmp_path, keepalive_seconds=keepalive_seconds)
    hub.pending_enrollments = enrollments.pending
    return hub


def _minted(name: str) -> IssuedCredential:
    return IssuedCredential(name=name, credential="tok-" + name, replaced=False)


def test_an_enrollment_announcement_reaches_every_subscriber_unidentified(tmp_path: Path) -> None:
    # Ruled: every /stream subscriber sees enrollment frames and only the bot acts on one, so there
    # is no per-client filtering to assert around. Unidentified like the state frames — the connect
    # seed, not an `id:` and a cursor, is what makes a reconnect whole.
    pending = PendingEnrollments()

    async def scenario() -> None:
        hub = _enrolling_hub(tmp_path, pending)
        bot, mcp = await hub.open(BOT), await hub.open("mcp")
        request = pending.park("laptop", replaces_existing=True)
        hub.publish_enrollment(request)

        for stream in (bot, mcp):
            frame = await anext(stream)
            assert _kind(frame) == "enrollment"
            assert b"\nid: " not in frame
            assert _payload(frame) == {
                "requestId": request.request_id,
                "name": "laptop",
                "verificationCode": request.verification_code,
                "replacesExisting": True,
            }
        await bot.aclose()
        await mcp.aclose()

    asyncio.run(scenario())


def test_a_subscriber_attaching_mid_window_is_handed_what_is_still_parked(tmp_path: Path) -> None:
    # V17, the whole reason this channel is seeded rather than replayed: the bot reconnects on its
    # own backoff and keeps no cursor, so a request announced into a disconnected bot would strand
    # — the operator sees no prompt and the machine polls until the TTL with nothing saying why.
    pending = PendingEnrollments()

    async def scenario() -> None:
        hub = _enrolling_hub(tmp_path, pending)
        first = pending.park("laptop", replaces_existing=False)
        second = pending.park("desktop", replaces_existing=False)

        stream = await hub.open(BOT)
        seeded = [_payload(await anext(stream)) for _ in range(2)]
        assert {frame["requestId"] for frame in seeded} == {first.request_id, second.request_id}
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_the_connect_seed_and_a_publish_of_the_same_request_are_one_frame(tmp_path: Path) -> None:
    # The slot is keyed by request id, which is what makes the race between a park and a connect
    # harmless: the snapshot is read after the subscriber is registered, so a request landing
    # between the two is written twice and sent once.
    pending = PendingEnrollments()

    async def scenario() -> None:
        hub = _enrolling_hub(tmp_path, pending)
        request = pending.park("laptop", replaces_existing=False)
        stream = await hub.open(BOT)
        hub.publish_enrollment(request)

        assert _payload(await anext(stream))["requestId"] == request.request_id
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_request_already_answered_is_not_seeded(tmp_path: Path) -> None:
    # What a connecting subscriber is owed is what is still ANSWERABLE. An approved or denied
    # request is not, so a reconnect raises no second prompt for a settled one — and a denial is
    # held to its TTL for the asking machine's poll, which must not put it back on this stream.
    pending = PendingEnrollments()

    async def scenario() -> None:
        hub = _enrolling_hub(tmp_path, pending)
        approved = pending.park("approved-one", replaces_existing=False)
        denied = pending.park("denied-one", replaces_existing=False)
        still_open = pending.park("open-one", replaces_existing=False)
        assert pending.approve(approved.request_id, _minted) is not None
        assert pending.deny(denied.request_id) is not None

        stream = await hub.open(BOT)
        assert _payload(await anext(stream))["requestId"] == still_open.request_id
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_request_past_its_ttl_is_not_seeded(tmp_path: Path) -> None:
    # The seed is the pending set's own view, so the TTL that stops a request being answerable is
    # the same one that stops it being announced — no second expiry rule lives in the hub.
    now = [1000.0]
    pending = PendingEnrollments(ttl_seconds=60.0, clock=lambda: now[0])

    async def scenario() -> None:
        hub = _enrolling_hub(tmp_path, pending)
        pending.park("laptop", replaces_existing=False)
        now[0] += 61.0

        stream = await hub.open(BOT)
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


# --- the session channel and its connect seed (slice 189) --------------------------------


def _sessions(*names: str, mode: SessionMode = SessionMode.interactive) -> list[SessionView]:
    return [session_view(name, mode=mode) for name in names]


def test_a_session_set_rides_its_own_env_keyed_frame(tmp_path: Path) -> None:
    # The whole set, both kinds, under the env it belongs to — never a delta, so a frame replaces
    # what the subscriber holds for that env rather than amending it.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
        hub.publish_sessions(ENV_A, _sessions("claude", "batch-1"))

        frame = await anext(stream)
        assert _kind(frame) == "sessions"
        payload = _payload(frame)
        assert payload["envId"] == ENV_A
        assert [s["name"] for s in payload["sessions"]] == ["claude", "batch-1"]
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_headless_session_rides_the_frame_on_the_same_terms(tmp_path: Path) -> None:
    # V02: the set is unified across both kinds and the frame carries the `mode` discriminator, so
    # a client that wants to tell them apart can — the stream does no filtering of its own.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
        hub.publish_sessions(
            ENV_A, _sessions("claude") + _sessions("batch-1", mode=SessionMode.headless)
        )

        modes = [s["mode"] for s in _payload(await anext(stream))["sessions"]]
        assert modes == ["interactive", "headless"]
        await stream.aclose()

    asyncio.run(scenario())


def test_a_subscriber_is_seeded_with_every_envs_set_on_connect(tmp_path: Path) -> None:
    # The session channel's policy is the enrollment one, not the state one: there is no fleet-wide
    # session route for a client to reconcile against, so a subscriber that saw no frame could not
    # tell "no sessions" from "not told yet". Every env the hub holds a set for is seeded.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.publish_sessions(ENV_A, _sessions("claude"))
        hub.publish_sessions(ENV_B, [])

        stream = await hub.open(BOT)
        seeded = {}
        for _ in range(2):
            payload = _payload(await anext(stream))
            seeded[payload["envId"]] = [s["name"] for s in payload["sessions"]]
        # The empty set is seeded too: "this env has no sessions" is what the desktop draws no
        # expander from, and silence would not say it.
        assert seeded == {ENV_A: ["claude"], ENV_B: []}
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_an_unchanged_session_set_is_suppressed(tmp_path: Path) -> None:
    # The channel's own gate over the whole set: the reconciler publishes on every reconcile, and
    # only a set that actually moved wakes a subscriber.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
        hub.publish_sessions(ENV_A, _sessions("claude"))
        assert _kind(await anext(stream)) == "sessions"
        hub.publish_sessions(ENV_A, _sessions("claude"))
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_the_two_env_keyed_channels_gate_independently(tmp_path: Path) -> None:
    # V17 — why the set is its own frame rather than a field on the projection: a Claude turn moves
    # the set and nothing else, and it must not re-render an env's card. Both ways round.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.publish(ENV_A, _env())
        hub.publish_sessions(ENV_A, _sessions("claude"))
        stream = await hub.open(BOT)

        # a turn boundary: the set moves, the projection stands still
        hub.publish(ENV_A, _env())
        hub.publish_sessions(ENV_A, _sessions("claude", "batch-1"))
        assert _kind(await anext(stream)) == "sessions"

        # a lifecycle move: the projection changes, the set stands still
        hub.publish(ENV_A, _env(status=EnvStatus.stopping))
        hub.publish_sessions(ENV_A, _sessions("claude", "batch-1"))
        assert _kind(await anext(stream)) == "state"
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_pending_set_coalesces_latest_wins_per_env(tmp_path: Path) -> None:
    # Same policy as the state channel, and for the same reason: one slot per env, so a client that
    # stops draining is caught up rather than backfilled — and the publisher never waits on it.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)

        def publisher() -> None:
            for i in range(50):
                hub.publish_sessions(ENV_A, _sessions(f"a{i}"))
                hub.publish_sessions(ENV_B, _sessions(f"b{i}"))

        thread = threading.Thread(target=publisher, name="session-publisher")
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive(), "publish_sessions blocked on a subscriber not draining"

        first, second = _payload(await anext(stream)), _payload(await anext(stream))
        assert {p["envId"]: [s["name"] for s in p["sessions"]] for p in (first, second)} == {
            ENV_A: ["a49"],
            ENV_B: ["b49"],
        }
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_departed_env_drops_its_session_slot_with_its_state_slot(tmp_path: Path) -> None:
    # The `gone` frame is that env's last word on either channel: a set drained behind it would
    # describe an env the client has already dropped.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.publish(ENV_A, _env())
        stream = await hub.open(BOT)
        hub.publish_sessions(ENV_A, _sessions("claude"))
        hub.forget(ENV_A)

        assert _kind(await anext(stream)) == "gone"
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_departure_clears_the_session_gate_so_a_re_created_env_is_told_again(
    tmp_path: Path,
) -> None:
    # `forget` drops the session gate's memory as well as the slot, so the same env-id coming back
    # with the same set is a change again rather than a suppressed repeat — and a subscriber that
    # connects after the departure is seeded with nothing for it.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.publish(ENV_A, _env())
        hub.publish_sessions(ENV_A, _sessions("claude"))
        hub.forget(ENV_A)

        stream = await hub.open(BOT)
        assert await _quiet(stream)
        await stream.aclose()

        hub.publish(ENV_A, _env())
        again = await hub.open(BOT)
        hub.publish_sessions(ENV_A, _sessions("claude"))
        assert _payload(await anext(again))["envId"] == ENV_A
        await again.aclose()

    asyncio.run(scenario())


def test_the_connect_seed_and_a_concurrent_publish_are_one_frame(tmp_path: Path) -> None:
    # The seed is taken under the registration lock, so a set published between the two lands in
    # the same slot the seed did — latest wins, one frame, and never the stale seeded value.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.publish_sessions(ENV_A, _sessions("claude"))
        stream = await hub.open(BOT)
        hub.publish_sessions(ENV_A, _sessions("claude", "batch-1"))

        payload = _payload(await anext(stream))
        assert [s["name"] for s in payload["sessions"]] == ["claude", "batch-1"]
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_session_frame_carries_no_identity(tmp_path: Path) -> None:
    # Unidentified and never replayed, like the state frames: what makes a reconnect whole here is
    # the connect seed, not an `id:` and a cursor.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
        hub.publish_sessions(ENV_A, _sessions("claude"))
        assert set(_fields(await anext(stream))) == {"event", "data"}
        await stream.aclose()

    asyncio.run(scenario())


# --- the timer channel (slice 227) ------------------------------------------------------

TIMER_A = "0a1b2c3d"
TIMER_B = "1f2e3d4c"


def _timer(timer_id: str = TIMER_A, *, title: str = "Nightly triage") -> Timer:
    return Timer(
        timer_id=timer_id,
        repo="pvginkel/DesignAssistant",
        title=title,
        prompt="Triage.",
        cron="0 3 * * *",
        timezone="Europe/Amsterdam",
        created_at=datetime(2026, 9, 18, 8, 0, tzinfo=UTC),
        next_run_at=datetime(2026, 9, 19, 1, 0, tzinfo=UTC),
        last_forced_stop=None,
        failed_runs=None,
        retry_at=None,
        in_error=False,
    )


def test_a_timer_rides_its_own_frame_whole_and_unidentified(tmp_path: Path) -> None:
    # V09: `timer` carries the whole resource, with no `id:` and so no cursor to resume from.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
        hub.publish_timers([_timer()])

        frame = await anext(stream)
        assert set(_fields(frame)) == {"event", "data"}
        assert _kind(frame) == "timer"
        assert _payload(frame) == _timer().model_dump(mode="json", by_alias=True)
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_subscriber_is_seeded_with_every_timer_on_connect(tmp_path: Path) -> None:
    # V09: the seed is every timer the hub holds, before any further change.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.publish_timers([_timer(TIMER_A), _timer(TIMER_B)])

        stream = await hub.open(BOT)
        seeded = [await anext(stream), await anext(stream)]
        assert [_kind(f) for f in seeded] == ["timer", "timer"]
        assert {_payload(f)["timerId"] for f in seeded} == {TIMER_A, TIMER_B}
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_only_the_timers_that_moved_ride_a_frame(tmp_path: Path) -> None:
    # The store hands over the whole set on every commit; the hub's gate is what keeps a change
    # to one timer from re-sending the others, and an unchanged set from sending anything.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.publish_timers([_timer(TIMER_A), _timer(TIMER_B)])
        stream = await hub.open(BOT)
        await anext(stream)
        await anext(stream)

        hub.publish_timers([_timer(TIMER_A), _timer(TIMER_B, title="Renamed")])
        frame = await anext(stream)
        assert (_payload(frame)["timerId"], _payload(frame)["title"]) == (TIMER_B, "Renamed")
        hub.publish_timers([_timer(TIMER_A), _timer(TIMER_B, title="Renamed")])
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_a_timer_missing_from_the_set_rides_timer_gone_once(tmp_path: Path) -> None:
    # V15: a deleted timer's last word is `timer-gone` carrying its id alone, sent once, and a
    # subscriber attaching afterwards is not seeded with it.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.publish_timers([_timer(TIMER_A), _timer(TIMER_B)])
        stream = await hub.open(BOT)
        await anext(stream)
        await anext(stream)

        hub.publish_timers([_timer(TIMER_A)])
        frame = await anext(stream)
        assert (_kind(frame), _payload(frame)) == ("timer-gone", {"timerId": TIMER_B})
        hub.publish_timers([_timer(TIMER_A)])
        assert await _quiet(stream)
        await stream.aclose()

        later = await hub.open(BOT)
        assert _payload(await anext(later))["timerId"] == TIMER_A
        assert await _quiet(later)
        await later.aclose()

    asyncio.run(scenario())


def test_a_pending_timer_coalesces_latest_wins_and_a_deletion_overrides_it(
    tmp_path: Path,
) -> None:
    # One slot per timer id: a subscriber that has not drained is sent the latest value only, and
    # a deletion landing on a pending change leaves the departure alone.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
        hub.publish_timers([_timer(TIMER_A, title="first"), _timer(TIMER_B)])
        hub.publish_timers([_timer(TIMER_A, title="second"), _timer(TIMER_B)])
        hub.publish_timers([_timer(TIMER_A, title="second")])

        first, second = await anext(stream), await anext(stream)
        assert (_kind(first), _payload(first)["title"]) == ("timer", "second")
        assert (_kind(second), _payload(second)) == ("timer-gone", {"timerId": TIMER_B})
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


def test_the_timer_seed_and_a_concurrent_change_are_one_frame(tmp_path: Path) -> None:
    # The seed is taken under the registration lock, so a change published right after lands in
    # the seeded slot — latest wins, one frame, never the stale seeded value.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.publish_timers([_timer(title="before")])
        stream = await hub.open(BOT)
        hub.publish_timers([_timer(title="after")])

        assert _payload(await anext(stream))["title"] == "after"
        assert await _quiet(stream)
        await stream.aclose()

    asyncio.run(scenario())


# --- the usage channel (slice 251) ------------------------------------------------------


def _reading(share: float = 0.08, *, stale_reason: UsageStaleReason | None = None) -> UsageReading:
    return UsageReading(
        taken_at=datetime(2026, 10, 26, 19, 51, 20, tzinfo=UTC),
        stale=stale_reason is not None,
        stale_reason=stale_reason,
        windows=[
            UsageWindow(
                window=UsageWindowName.five_hour,
                share=share,
                resets_at=datetime(2026, 10, 26, 21, tzinfo=UTC),
            )
        ],
        answer={"five_hour": {"utilization": share * 100, "locked_reason": None}},
    )


def test_a_usage_reading_rides_its_own_frame_whole_and_unidentified(tmp_path: Path) -> None:
    # V03/V04: `usage` carries the reading as `GET /usage` answers it, to every subscriber, with
    # no `id:` and so no cursor to resume from.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        streams = [await hub.open(BOT), await hub.open("mcp")]
        hub.publish_usage(_reading())
        for stream in streams:
            frame = await anext(stream)
            assert set(_fields(frame)) == {"event", "data"}
            assert _kind(frame) == "usage"
            assert _payload(frame) == _reading().model_dump(mode="json", by_alias=True)
            await stream.aclose()

    asyncio.run(scenario())


def test_a_subscriber_is_seeded_with_the_current_usage_reading_on_connect(tmp_path: Path) -> None:
    # V04: the seed is the poll's reading as it stands, "no reading yet" included, before any
    # further change.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        hub.current_usage = lambda: NO_READING_YET
        stream = await hub.open(BOT)
        frame = await anext(stream)
        assert _kind(frame) == "usage"
        assert _payload(frame) == {
            "takenAt": None,
            "stale": True,
            "staleReason": "no-reading-yet",
            "windows": [],
            "answer": None,
        }
        assert await _quiet(stream)

    asyncio.run(scenario())


def test_a_usage_reading_equal_to_the_last_rides_a_frame_again(tmp_path: Path) -> None:
    # No gate on this channel: each publish is a poll's, and a drained subscriber gets each one.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
        for _ in range(2):
            hub.publish_usage(_reading())
            assert _payload(await anext(stream)) == _reading().model_dump(
                mode="json", by_alias=True
            )
        assert await _quiet(stream)

    asyncio.run(scenario())


def test_a_pending_usage_reading_coalesces_latest_wins(tmp_path: Path) -> None:
    # V04: one slot per subscriber — one that has not drained is caught up with the newest
    # reading, not backfilled with each one it missed.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        stream = await hub.open(BOT)
        hub.publish_usage(_reading(0.08))
        hub.publish_usage(_reading(0.08, stale_reason=UsageStaleReason.rate_limited))
        hub.publish_usage(_reading(0.09))

        assert _payload(await anext(stream)) == _reading(0.09).model_dump(
            mode="json", by_alias=True
        )
        assert await _quiet(stream)

    asyncio.run(scenario())


def test_the_usage_seed_and_a_concurrent_publish_are_one_frame(tmp_path: Path) -> None:
    # V04: the seed is taken under the registration lock, so a reading published while the
    # subscriber attaches lands in the seeded slot — latest wins, one frame, never the older seed.
    async def scenario() -> None:
        hub = _hub(tmp_path)
        held = [_reading(0.08)]
        hub.current_usage = lambda: held[0]
        stream = await hub.open(BOT)
        held[0] = _reading(0.09)
        hub.publish_usage(held[0])

        assert _payload(await anext(stream))["windows"][0]["share"] == 0.09
        assert await _quiet(stream)

    asyncio.run(scenario())
