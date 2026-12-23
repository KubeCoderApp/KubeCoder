"""The bot's fleet subscription (surface ①) — dial → seed → dispatch → reconnect.

Every collaborator is injected, so the subscriber runs here with no network and no live loop: the
stream is a scripted list of SSE lines (:class:`~bot.tests.conftest.FakeStream`), the renderer is
the real one behind the recording Telegram transport, and the injected ``sleep`` is what ends a
loop whose production job is to run forever.
"""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from kubecoder_bot import render
from kubecoder_bot.render import EnvList, cb
from kubecoder_bot.state import EnvListView, EnvScreen, EnvView, Live
from kubecoder_bot.stream import BACKOFF_BASE_SECONDS, FleetSubscriber
from kubecoder_contracts import EnvStatus, TimerFailureReason

from .conftest import (
    ALERT_CHAT_ID,
    CHAT_ID,
    FakeStream,
    controller_down_error,
    drive,
    enrollment_frame_lines,
    gone_frame_lines,
    make_enrollment,
    make_env,
    make_session,
    make_timer,
    notification_frame_lines,
    ready_env,
    sessions_frame_lines,
    state_frame_lines,
    timer_failure,
    timer_frame_lines,
    timer_gone_frame_lines,
)


class _Stop(Exception):
    """Ends ``run()``, which never returns on its own — raised from the injected backoff sleep."""


class Sleeper:
    """The injected backoff sleep: records every delay and stops the run after ``stop_after``."""

    def __init__(self, stop_after: int = 1) -> None:
        self.delays: list[float] = []
        self._stop_after = stop_after

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        if len(self.delays) >= self._stop_after:
            raise _Stop


async def _consume(d, stream: FakeStream, *, stop_after: int = 1) -> Sleeper:
    """Run the subscriber against ``stream`` until the injected sleep has fired ``stop_after``
    times — one per connect attempt, since every attempt ends in a backoff — and the repaints its
    frames scheduled have landed."""
    sleeper = Sleeper(stop_after)
    subscriber = FleetSubscriber(d.events, open_stream=stream.open, sleep=sleeper)
    with pytest.raises(_Stop):
        await subscriber.run()
    await d.settle()
    return sleeper


def _failed_env(env_id: str = "e-1"):
    """An env at ``error``: its frame, first seen after the seed, is an arrival at error and sends
    the one alert — what these tests count to see that a frame was dispatched."""
    return make_env(env_id, status=EnvStatus.error).model_copy(
        update={"status_reason": "image pull failed"}
    )


def test_a_state_frame_edits_the_envs_card_and_sends_nothing(controller) -> None:  # V02
    async def body(d) -> None:
        d.state.show(CHAT_ID, 55, EnvView("e-1", EnvList.active, EnvScreen.card))
        await _consume(d, FakeStream(state_frame_lines(ready_env("e-1"))))
        assert d.rec.of("sendMessage") == []
        edits = d.rec.of("editMessageText")
        assert edits[-1]["message_id"] == 55
        assert "Running" in edits[-1]["text"]

    drive(controller, body)


def test_a_state_frame_for_an_env_arriving_at_error_alerts(controller) -> None:
    async def body(d) -> None:
        await _consume(d, FakeStream(state_frame_lines(_failed_env("e-1"))))
        sends = d.rec.of("sendMessage")
        assert [p["chat_id"] for p in sends] == [ALERT_CHAT_ID]
        assert sends[0]["text"] == "❌ e-1 failed: image pull failed"

    drive(controller, body)


def test_a_gone_frame_backs_the_card_out_to_its_list(controller) -> None:  # V07 / 241 §3.5
    # The connect's own seed adopts the env; the frame read after it departs it, and the card on
    # screen backs out onto the list it came from — one repaint, the latest state winning.
    controller.list_result = [make_env("e-1", name="My Env")]

    async def body(d) -> None:
        d.state.show(CHAT_ID, 55, EnvView("e-1", EnvList.stopped, EnvScreen.card))
        await _consume(d, FakeStream(gone_frame_lines("e-1")))
        edits = d.rec.of("editMessageText")
        assert {p["message_id"] for p in edits} == {55}
        assert edits[-1]["text"] == render.env_list([], view=EnvList.stopped).text
        assert d.state.live(CHAT_ID) == Live(55, EnvListView(EnvList.stopped))
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_a_sessions_frame_reaches_its_own_handler(controller) -> None:  # V01/V06
    # The fifth frame kind, off the wire: it names an env like `state` and `gone` do, but the
    # branch it must reach is the one that re-renders that env's Sessions list — the only screen
    # the set is on. A misroute to `handle_state` would fail to validate; one to the notification
    # handler would broadcast instead of editing.
    async def body(d) -> None:
        await d.sessions_frame("e-1", [make_session("claude")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)  # the list is on screen
        sends_before = len(d.rec.of("sendMessage"))

        lines = sessions_frame_lines(
            "e-1", [make_session("claude"), make_session("claude-2", title="Rework the UX")]
        )
        await _consume(d, FakeStream(lines))

        assert len(d.rec.of("sendMessage")) == sends_before  # edited, never broadcast
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80
        assert d.rec.last_button_text()[:2] == ["claude", "Rework the UX"]

    drive(controller, body)


def test_a_notification_frame_broadcasts_and_its_id_is_ignored(controller) -> None:  # V05
    # The one frame kind carrying an ``id:``. The bot reads it as nothing — it keeps no position,
    # because the controller holds this client's cursor — and renders the message.
    async def body(d) -> None:
        lines = notification_frame_lines("e-1", "Build <b>done</b>", frame_id=7)
        await _consume(d, FakeStream(lines))
        sends = d.rec.of("sendMessage")
        assert [p["chat_id"] for p in sends] == [ALERT_CHAT_ID]
        assert "Build <b>done</b>" in sends[0]["text"]

    drive(controller, body)


def test_an_enrollment_frame_reaches_its_own_handler(controller) -> None:  # 187 V10/V28
    # The fourth frame kind, and the one the dispatch ladder's shape used to endanger: it names no
    # env, so the bare `else` that once ended `_deliver` would have handed it to the NOTIFICATION
    # handler — misrouted, not ignored, and no gate in this repo type-checks that. What proves the
    # explicit branch is the prompt: only `handle_enrollment` renders the code and the two answers.
    async def body(d) -> None:
        request = make_enrollment("vscode-laptop", verification_code="418293")
        await _consume(d, FakeStream(enrollment_frame_lines(request)))
        sends = d.rec.of("sendMessage")
        assert [p["chat_id"] for p in sends] == [ALERT_CHAT_ID]
        assert "vscode-laptop" in sends[0]["text"]
        assert "418293" in sends[0]["text"]
        assert d.rec.last_button_text() == ["Approve", "Deny"]

    drive(controller, body)


def test_a_reconnect_re_announcing_an_announced_request_posts_nothing(controller) -> None:
    # The controller seeds every still-pending request on connect, so a reconnect announces one the
    # bot already posted. A request id is announced once for the life of the process.
    async def body(d) -> None:
        lines = enrollment_frame_lines(make_enrollment())
        await _consume(d, FakeStream(lines, lines), stop_after=2)
        assert len(d.rec.of("sendMessage")) == 1

    drive(controller, body)


def test_a_prompt_that_reached_no_alerts_chat_is_posted_on_the_re_announcement(
    controller,
) -> None:
    # The prd bot not yet in its alerts group: the first announcement reaches no chat, so the id
    # does not count as announced, and the next connect's re-announcement posts it.
    async def body(d) -> None:
        lines = enrollment_frame_lines(make_enrollment())
        d.rec.fail_endpoints = frozenset({"sendMessage"})
        await _consume(d, FakeStream(lines))
        d.rec.fail_endpoints = frozenset()
        await _consume(d, FakeStream(lines, lines), stop_after=2)
        sends = d.rec.of("sendMessage")
        # the failed attempt, then the one posted; the last re-announcement posts nothing
        assert [p["chat_id"] for p in sends] == [ALERT_CHAT_ID] * 2

    drive(controller, body)


def test_a_timer_frame_reaches_its_own_handler(controller) -> None:  # 228 V03
    # The first frame adopts the timer silently; the second, its run ended in `lastFailure`, is
    # what only `handle_timer` turns into the skip message.
    async def body(d) -> None:
        skipped = make_timer(last_failure=timer_failure(TimerFailureReason.no_environment))
        lines = [*timer_frame_lines(make_timer()), *timer_frame_lines(skipped)]
        await _consume(d, FakeStream(lines))
        sends = d.rec.of("sendMessage")
        assert [p["chat_id"] for p in sends] == [ALERT_CHAT_ID]
        assert sends[0]["text"].startswith("⏭ Timer skipped: Nightly triage")

    drive(controller, body)


def test_a_timer_gone_frame_reaches_its_own_handler(controller) -> None:  # 228 V13
    async def body(d) -> None:
        lines = [
            *timer_frame_lines(make_timer("a")),
            *timer_frame_lines(make_timer("b")),
            *timer_gone_frame_lines("a"),
            *timer_gone_frame_lines("never-held"),
        ]
        await _consume(d, FakeStream(lines))
        assert [t.timer_id for t in d.timers.timers()] == ["b"]
        assert d.rec.of("sendMessage") == []  # a departure announces nothing

    drive(controller, body)


def test_a_reconnect_replaces_the_held_timers(controller) -> None:  # 228 V21 (A1)
    # The timer seed carries no end marker, so the clear at the connect's seed is what drops a timer
    # deleted while the stream was down; and every timer the new connection seeds is a first
    # sighting, so a record that moved while the bot was away announces nothing.
    async def body(d) -> None:
        moved = make_timer("a", last_failure=timer_failure())
        stream = FakeStream(
            [*timer_frame_lines(make_timer("a")), *timer_frame_lines(make_timer("b"))],
            timer_frame_lines(moved),
        )
        await _consume(d, stream, stop_after=2)
        assert [t.timer_id for t in d.timers.timers()] == ["a"]
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_keepalive_comments_are_ignored(controller) -> None:
    # The 20s keepalive is a comment line: it keeps the stream inside the ingress read timeout and
    # is not a frame.
    async def body(d) -> None:
        lines = [": keepalive", "", *state_frame_lines(_failed_env("e-1")), ": keepalive", ""]
        await _consume(d, FakeStream(lines))
        assert len(d.rec.of("sendMessage")) == 1

    drive(controller, body)


def test_a_malformed_frame_is_skipped_and_the_stream_survives(controller) -> None:
    async def body(d) -> None:
        lines = ["event: state", "data: {not-json", "", *state_frame_lines(_failed_env("e-1"))]
        await _consume(d, FakeStream(lines))
        sends = d.rec.of("sendMessage")
        assert len(sends) == 1  # the good frame after it still rendered
        assert "e-1 failed" in sends[0]["text"]

    drive(controller, body)


def test_an_unknown_frame_kind_is_ignored(controller) -> None:
    # A kind this build does not know is skipped rather than dropping the subscription — the state
    # it would have carried rides the next state frame anyway.
    async def body(d) -> None:
        lines = ["event: tomorrow", "data: {}", "", *state_frame_lines(_failed_env("e-1"))]
        await _consume(d, FakeStream(lines))
        assert len(d.rec.of("sendMessage")) == 1

    drive(controller, body)


def test_a_usage_frame_is_dropped_without_a_warning(controller, caplog) -> None:
    # Slice 251 V11: the controller sends `usage` on every connect and after every poll, and the bot
    # has no use for it — it reaches no handler, and unlike a kind this build does not know it logs
    # nothing.
    usage = (
        '{"takenAt":null,"stale":true,"staleReason":"no-reading-yet","windows":[],"answer":null}'
    )

    async def body(d) -> None:
        lines = [
            *("event: usage", f"data: {usage}", ""),
            *("event: tomorrow", "data: {}", ""),
            *state_frame_lines(_failed_env("e-1")),
        ]
        await _consume(d, FakeStream(lines))
        assert len(d.rec.of("sendMessage")) == 1

    with caplog.at_level(logging.WARNING, logger="kubecoder_bot.stream"):
        drive(controller, body)
    warned = [r.getMessage() for r in caplog.records if r.name == "kubecoder_bot.stream"]
    assert warned == ["ignoring unknown fleet-stream frame kind 'tomorrow'"]


def test_the_seed_runs_with_the_stream_open_and_before_any_frame(controller) -> None:  # V03/V10
    # Subscribe, then fetch, then render: at the moment the fleet is fetched the stream is already
    # open (so a change landing between the two is not lost), and nothing has been rendered yet (so
    # nothing is ever announced against an empty baseline).
    async def body(d) -> None:
        stream = FakeStream(state_frame_lines(_failed_env("e-1")))
        at_fetch: list[tuple[bool, int]] = []
        d.controller.on_call = lambda call: at_fetch.append(
            (stream.dialed.is_set(), len(d.rec.of("sendMessage")))
        )
        await _consume(d, stream)
        assert at_fetch == [(True, 0)]
        assert len(d.rec.of("sendMessage")) == 1  # and the frame rendered after it

    drive(controller, body)


def test_a_dropped_stream_reconnects_and_re_seeds(controller) -> None:
    # EOF is a reconnect, and the reconnect takes the same sequence: the fetch is what reconciles
    # whatever changed while the bot was away.
    async def body(d) -> None:
        stream = FakeStream([], state_frame_lines(_failed_env("e-1")))
        sleeper = await _consume(d, stream, stop_after=2)
        assert stream.opens == 2
        assert sleeper.delays == [BACKOFF_BASE_SECONDS, BACKOFF_BASE_SECONDS]
        assert d.controller.calls == [("list_environments",), ("list_environments",)]
        assert len(d.rec.of("sendMessage")) == 1  # the frame the second connect carried

    drive(controller, body)


def test_a_connect_failure_backs_off_exponentially(controller) -> None:
    async def body(d) -> None:
        sleeper = await _consume(d, FakeStream(httpx.ConnectError("refused")), stop_after=3)
        assert sleeper.delays == [0.5, 1.0, 2.0]

    drive(controller, body)


def test_the_backoff_resets_on_a_good_connect(controller) -> None:
    # A healthy reconnect returns to base cadence: the failed attempt doubles the delay, the
    # connect that follows resets it.
    async def body(d) -> None:
        stream = FakeStream(httpx.ConnectError("refused"), [])
        sleeper = await _consume(d, stream, stop_after=2)
        assert sleeper.delays == [BACKOFF_BASE_SECONDS, BACKOFF_BASE_SECONDS]

    drive(controller, body)


def test_a_seed_the_controller_refuses_renders_nothing_and_reconnects(controller) -> None:
    # The successor to the boot-failing seed: a controller that will not answer the fetch is a
    # reconnect, and the frames waiting on that connection are never read — so no change is
    # rendered against a baseline the bot does not have.
    controller.raise_on["list_environments"] = controller_down_error()

    async def body(d) -> None:
        stream = FakeStream(state_frame_lines(_failed_env("e-1")))
        sleeper = await _consume(d, stream, stop_after=2)
        assert stream.opens == 2  # it kept trying
        assert sleeper.delays == [BACKOFF_BASE_SECONDS, BACKOFF_BASE_SECONDS]
        assert d.rec.of("sendMessage") == []  # and rendered nothing

    drive(controller, body)


def test_stop_cancels_the_subscription(controller) -> None:
    async def body(d) -> None:
        stream = FakeStream(state_frame_lines(ready_env("e-1")), park=True)
        subscriber = FleetSubscriber(d.events, open_stream=stream.open)
        subscriber.start()
        for _ in range(100):  # let it connect, seed, render and park
            if stream.drained.is_set():
                break
            await asyncio.sleep(0)
        assert stream.drained.is_set()
        await subscriber.stop()
        assert stream.opens == 1  # cancelled while parked, never re-dialled
        await subscriber.stop()  # idempotent: a second shutdown has nothing to join

    drive(controller, body)
