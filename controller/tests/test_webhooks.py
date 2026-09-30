"""Webhook delivery (slice 237): one JSON POST, retried on the operator's ruled schedule until a
``2xx`` or the hour is up, held in memory only.

Time is faked: the sender's sleep advances the clock its span is measured on, so an hour of
retries runs at once.
"""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from kubecoder_contracts import PromptRunAccepted
from kubecoder_controller.webhooks import ATTEMPT_TIMEOUT, WebhookSender

URL = "https://hooks.example/prompt-runs"
LABEL = "prompt run 8c1f4e2a9b7d3c60"
BODY = PromptRunAccepted(run_id="8c1f4e2a9b7d3c60")

Answer = httpx.Response | Exception


class Clock:
    """The sender's monotonic clock and its sleep, which advances it."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Receiver:
    """A webhook receiver behind a mock transport: each request it got, when on the clock it came,
    and what it answered — ``answers`` in turn, the last one for good."""

    def __init__(self, clock: Clock, answers: list[Answer], *, takes: float = 0.0) -> None:
        self.clock = clock
        self.answers = answers
        self.takes = takes  # the clock time an attempt takes
        self.requests: list[httpx.Request] = []
        self.times: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.times.append(self.clock.now)
        self.clock.now += self.takes
        answer = self.answers[min(len(self.requests), len(self.answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _sender(receiver: Receiver, clock: Clock) -> WebhookSender:
    client = httpx.AsyncClient(transport=httpx.MockTransport(receiver))
    return WebhookSender(client, sleep=clock.sleep, monotonic=clock)


def _deliver(receiver: Receiver, clock: Clock) -> None:
    async def scenario() -> None:
        sender = _sender(receiver, clock)
        sender.deliver(LABEL, URL, BODY)
        await asyncio.gather(*sender._tasks)

    asyncio.run(scenario())


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "kubecoder_controller.webhooks"]


@pytest.mark.parametrize("status", [200, 202, 204])
def test_a_2xx_ends_the_delivery_at_its_first_attempt(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    # V04: one JSON POST of the body, camelCase, with no signature, secret or authorization header,
    # bounded by its own timeout.
    clock = Clock()
    receiver = Receiver(clock, [httpx.Response(status)])

    with caplog.at_level(logging.INFO):
        _deliver(receiver, clock)

    [request] = receiver.requests
    assert (request.method, str(request.url)) == ("POST", URL)
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {"runId": "8c1f4e2a9b7d3c60"}
    assert not {"authorization", "x-signature", "x-hub-signature-256"} & set(request.headers)
    assert request.extensions["timeout"] == ATTEMPT_TIMEOUT.as_dict()
    assert clock.sleeps == []
    assert _messages(caplog) == [f"{LABEL}: webhook delivered on attempt 1"]


def test_every_failure_is_retried_with_the_delay_doubling_from_one_second_until_a_2xx() -> None:
    # V04: a connection error, a timeout and any non-2xx answer, a redirect included, are failures.
    clock = Clock()
    receiver = Receiver(
        clock,
        [
            httpx.ConnectError("refused"),
            httpx.ReadTimeout("slow"),
            httpx.Response(500),
            httpx.Response(404),
            httpx.Response(302, headers={"Location": "https://elsewhere.example/"}),
            httpx.Response(200),
        ],
    )

    _deliver(receiver, clock)

    assert len(receiver.requests) == 6
    assert {str(r.url) for r in receiver.requests} == {URL}
    assert clock.sleeps == [1, 2, 4, 8, 16]


def test_attempts_span_the_hour_capped_at_five_minutes_apart_then_the_delivery_drops(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # V04 (review r1 F1): the delay doubles to its 5-minute cap and the attempts go on across the
    # whole hour after the first — twenty of them — and none starts past it.
    clock = Clock()
    receiver = Receiver(clock, [httpx.Response(503)])

    with caplog.at_level(logging.INFO):
        _deliver(receiver, clock)

    assert clock.sleeps == [1, 2, 4, 8, 16, 32, 64, 128, 256] + [300] * 10
    assert receiver.times == [0, 1, 3, 7, 15, 31, 63, 127, 255, 511] + [
        811 + 300 * n for n in range(10)
    ]
    assert receiver.times[-1] + 300 > 3600
    assert _messages(caplog)[-1] == (
        f"{LABEL}: webhook delivery dropped after 20 attempts; the last one failed: answered 503"
    )


def test_an_attempts_own_time_counts_toward_the_hour() -> None:
    # V04: the hour runs from the first attempt's start, whatever the attempts themselves take.
    clock = Clock()
    receiver = Receiver(clock, [httpx.ReadTimeout("slow")], takes=10.0)

    _deliver(receiver, clock)

    assert receiver.times == [0, 11, 23, 37, 55, 81, 123, 197, 335, 601] + [
        911 + 310 * n for n in range(9)
    ]
    assert receiver.times[-1] + 10 + 300 > 3600


def test_a_failure_with_no_message_is_named_by_its_kind(caplog: pytest.LogCaptureFixture) -> None:
    clock = Clock()
    receiver = Receiver(clock, [httpx.ConnectTimeout("")])

    with caplog.at_level(logging.WARNING):
        _deliver(receiver, clock)

    assert _messages(caplog)[-1].endswith("the last one failed: ConnectTimeout")


def test_deliver_answers_at_once_and_stop_drops_every_pending_delivery() -> None:
    # V04: a delivery is a task of its own, so the caller never waits on the receiver; stopping the
    # sender — a controller shutdown — cancels what is pending, and nothing sends it again.
    clock = Clock()
    receiver = Receiver(clock, [httpx.Response(503)])

    async def hold(_seconds: float) -> None:
        await asyncio.Event().wait()  # the retry waits until the delivery is cancelled

    async def scenario() -> None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(receiver))
        sender = WebhookSender(client, sleep=hold, monotonic=clock)
        sender.deliver(LABEL, URL, BODY)
        sender.deliver("prompt run 0000000000000001", URL, BODY)
        assert receiver.requests == []
        async with asyncio.timeout(5):
            while len(receiver.requests) < 2:
                await asyncio.sleep(0.005)
        await sender.stop()
        await asyncio.sleep(0.01)
        assert sender._tasks == set()

    asyncio.run(scenario())

    assert len(receiver.requests) == 2
