"""The usage poll (slice 251): the reading it builds off the OAuth usage endpoint, the answer it
carries beside the figures, its cadence, its backoff, its staleness and the reading every poll
publishes, over a recording transport and a controllable clock — no network.

The endpoint's answer is ``fixtures/usage_endpoint_response.json``, a captured live response that
holds no secret.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from kubecoder_contracts import UsageReading, UsageStaleReason, UsageWindow, UsageWindowName
from kubecoder_controller.usage import (
    MAX_BACKOFF_SECONDS,
    NO_READING_YET,
    POLL_INTERVAL_SECONDS,
    USAGE_URL,
    UsagePoller,
    read_access_token,
)

ENDPOINT_BODY: dict[str, Any] = json.loads(
    (Path(__file__).parent / "fixtures" / "usage_endpoint_response.json").read_text()
)
ACCESS_TOKEN = "sk-ant-oat01-access-token-under-test"
REFRESH_TOKEN = "sk-ant-ort01-refresh-token-under-test"
START = datetime(2026, 10, 26, 19, 51, 20, 524890, tzinfo=UTC)
FIVE_HOUR = UsageWindow(
    window=UsageWindowName.five_hour, share=0.08, resets_at=datetime(2026, 10, 26, 21, tzinfo=UTC)
)
SEVEN_DAY = UsageWindow(
    window=UsageWindowName.seven_day, share=0.77, resets_at=datetime(2026, 10, 29, 10, tzinfo=UTC)
)


class Clock:
    def __init__(self, at: datetime = START) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at

    def advance(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)


class Endpoint:
    """A recording stand-in for the usage endpoint: every request is kept, and each is answered by
    the next queued answer — a response or an exception — or by the captured body once none is
    queued."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answers: list[httpx.Response | Exception] = []

    def queue(self, *answers: httpx.Response | Exception) -> None:
        self.answers.extend(answers)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.answers:
            return httpx.Response(200, json=ENDPOINT_BODY)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _credentials(
    home: Path, *, token: str = ACCESS_TOKEN, expires_at: datetime | None = None
) -> Path:
    path = home / ".claude" / ".credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    expires = expires_at or START + timedelta(hours=8)
    path.write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": token,
                    "refreshToken": REFRESH_TOKEN,
                    "expiresAt": int(expires.timestamp() * 1000),
                    "scopes": ["user:inference", "user:profile"],
                    "subscriptionType": "max",
                }
            }
        )
    )
    return path


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.clock = Clock()
        self.endpoint = Endpoint()
        self.path = _credentials(tmp_path)
        self.published: list[UsageReading] = []
        self.poller = UsagePoller(
            self.path,
            httpx.AsyncClient(transport=httpx.MockTransport(self.endpoint.handle)),
            publish=self.published.append,
            clock=self.clock,
        )

    def poll(self) -> tuple[int, float]:
        """One poll: how many readings it published, and the delay it asked for."""
        before = len(self.published)
        delay = asyncio.run(self.poller.poll_once())
        return len(self.published) - before, delay


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


def _wire(reading: UsageReading) -> dict[str, Any]:
    return reading.model_dump(mode="json", by_alias=True)


def _answer(status: int, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, headers=headers, json={"type": "error"})


def _with(extra: str) -> httpx.Response:
    """The captured body with one more field, ``"extra"``, holding ``extra`` as raw JSON text."""
    text = json.dumps(ENDPOINT_BODY)
    return httpx.Response(200, content=f'{text[:-1]}, "extra": {extra}}}'.encode())


def _nested(levels: int, kind: str) -> str:
    """JSON text nested ``levels`` deep, as objects or as arrays."""
    opening, closing = {"objects": ('{"a": ', "}"), "arrays": ("[", "]")}[kind]
    return opening * levels + "1" + closing * levels


# --- the reading -----------------------------------------------------------------------------


def test_the_reading_before_any_poll_is_no_reading_yet(harness: Harness) -> None:
    assert harness.poller.reading == NO_READING_YET
    assert _wire(harness.poller.reading) == {
        "takenAt": None,
        "stale": True,
        "staleReason": "no-reading-yet",
        "windows": [],
        "answer": None,
    }


def test_a_poll_reads_the_two_windows_off_the_captured_response(harness: Harness) -> None:
    # V01: the share is the endpoint's percent / 100, the reset time UTC to the whole second, and
    # `windows` carries nothing but `five_hour` and `seven_day` — no status, no per-model window.
    # The endpoint's whole answer goes beside them as it came.
    harness.poll()
    assert _wire(harness.poller.reading) == {
        "takenAt": "2026-10-26T19:51:20Z",
        "stale": False,
        "staleReason": None,
        "windows": [
            {"window": "five_hour", "share": 0.08, "resetsAt": "2026-10-26T21:00:00Z"},
            {"window": "seven_day", "share": 0.77, "resetsAt": "2026-10-29T10:00:00Z"},
        ],
        "answer": ENDPOINT_BODY,
    }


def test_the_answer_keeps_the_endpoint_s_key_order(harness: Harness) -> None:
    harness.poll()
    assert json.dumps(_wire(harness.poller.reading)["answer"]) == json.dumps(ENDPOINT_BODY)


def test_the_call_carries_the_bearer_and_the_verified_headers(harness: Harness) -> None:
    # V05: one GET of the usage endpoint, bearer the file's access token.
    harness.poll()
    [request] = harness.endpoint.requests
    assert (request.method, str(request.url)) == ("GET", USAGE_URL)
    assert request.headers["Authorization"] == f"Bearer {ACCESS_TOKEN}"
    assert request.headers["anthropic-beta"] == "oauth-2025-04-20"
    assert request.headers["User-Agent"] == "claude-code/2.1.310"
    assert request.headers["Accept"] == "application/json"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda body: body.update(five_hour=None),
        lambda body: body["five_hour"].update(resets_at=None),
    ],
    ids=["window-null", "resets-at-null"],
)
def test_a_window_answered_null_is_left_out(
    harness: Harness, mutate: Callable[[dict[str, Any]], Any]
) -> None:
    # KC-207: while no five-hour window is open the endpoint answers `resets_at: null` for it.
    body = copy.deepcopy(ENDPOINT_BODY)
    mutate(body)
    harness.endpoint.queue(httpx.Response(200, json=body))
    harness.poll()
    assert harness.poller.reading.windows == [SEVEN_DAY]
    assert not harness.poller.reading.stale


def test_the_share_is_not_clamped(harness: Harness) -> None:
    body = copy.deepcopy(ENDPOINT_BODY)
    body["seven_day"]["utilization"] = 104
    harness.endpoint.queue(httpx.Response(200, json=body))
    harness.poll()
    assert harness.poller.reading.windows[1].share == 1.04


@pytest.mark.parametrize(
    "mutate",
    [
        lambda body: body.pop("seven_day"),
        lambda body: body.update(five_hour=[]),
        lambda body: body["five_hour"].update(utilization="8"),
        lambda body: body["five_hour"].update(utilization=None),
        lambda body: body["five_hour"].update(resets_at="tomorrow"),
        lambda body: body["five_hour"].update(resets_at="2026-10-26T21:00:00"),
        lambda body: body["five_hour"].update(utilization=10**400),
        lambda body: body["five_hour"].update(resets_at="0001-01-01T00:00:00+14:00"),
    ],
    ids=[
        "no-window-key",
        "window-not-an-object",
        "utilization-a-string",
        "utilization-null",
        "resets-at-unparseable",
        "resets-at-naive",
        "utilization-out-of-range",
        "resets-at-out-of-range",
    ],
)
def test_a_body_this_cannot_read_is_an_endpoint_error_carrying_that_body(
    harness: Harness, mutate: Callable[[dict[str, Any]], Any]
) -> None:
    harness.poll()
    body = copy.deepcopy(ENDPOINT_BODY)
    mutate(body)
    harness.endpoint.queue(httpx.Response(200, json=body))
    harness.clock.advance(POLL_INTERVAL_SECONDS)
    published, delay = harness.poll()
    assert harness.poller.reading == UsageReading(
        taken_at=START.replace(microsecond=0),
        stale=True,
        stale_reason=UsageStaleReason.endpoint_error,
        windows=[FIVE_HOUR, SEVEN_DAY],
        answer=body,
    )
    assert (published, delay) == (1, 2 * POLL_INTERVAL_SECONDS)


def test_an_unreadable_body_is_carried_on_the_first_poll_too(harness: Harness) -> None:
    body = {"five_hour": None, "something_new": {"kept": None}}
    harness.endpoint.queue(httpx.Response(200, json=body))
    assert harness.poll()[0] == 1
    assert _wire(harness.poller.reading) == {
        "takenAt": None,
        "stale": True,
        "staleReason": "endpoint-error",
        "windows": [],
        "answer": body,
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("resets_at", "tomorrow"),
        ("resets_at", "0001-01-01T00:00:00+14:00"),
        ("utilization", 10**400),
    ],
    ids=["unparseable", "date-out-of-range", "figure-out-of-range"],
)
def test_the_warning_names_the_value_this_cannot_read(
    harness: Harness, caplog: pytest.LogCaptureFixture, field: str, value: Any
) -> None:
    body = copy.deepcopy(ENDPOINT_BODY)
    body["five_hour"][field] = value
    harness.endpoint.queue(httpx.Response(200, json=body))
    harness.poll()
    assert f"five_hour.{field}: {value!r}" in caplog.text


@pytest.mark.parametrize("held", [None, ENDPOINT_BODY], ids=["nothing-held", "an-answer-held"])
@pytest.mark.parametrize(
    "content",
    [
        b"<html>",
        b"",
        b'{"five_hour": "\xff"}',
        b"null",
        json.dumps([ENDPOINT_BODY]).encode(),
        _nested(100_000, "objects").encode(),
        _nested(100_000, "arrays").encode(),
    ],
    ids=[
        "not-json",
        "empty",
        "not-utf8",
        "null",
        "a-list",
        "objects-too-deep-to-parse",
        "arrays-too-deep-to-parse",
    ],
)
def test_a_body_that_is_no_json_object_is_an_endpoint_error_and_no_answer(
    harness: Harness, content: bytes, held: dict[str, Any] | None
) -> None:
    if held is not None:
        harness.poll()
    harness.endpoint.queue(httpx.Response(200, content=content))
    published, delay = harness.poll()
    reading = harness.poller.reading
    assert (reading.stale_reason, reading.answer) == (UsageStaleReason.endpoint_error, held)
    assert (published, delay) == (1, 2 * POLL_INTERVAL_SECONDS)


# --- an answer that cannot be sent on as it came ----------------------------------------------


@pytest.mark.parametrize(
    ("extra", "sent"),
    [
        (r'"a\ud800b"', "a\ufffdb"),
        (r'"\udc00"', "\ufffd"),
        (r'{"\ud800": [{"\udfffk": 1}]}', {"\ufffd": [{"\ufffdk": 1}]}),
        (r'"\ud83d\ude00"', "\U0001f600"),
        (r'"\\ud800"', r"\ud800"),
        ('[NaN, 1e999, -Infinity, {"a": NaN}]', [None, None, None, {"a": None}]),
        ("123456789012345678901234567890", 123456789012345678901234567890),
    ],
    ids=[
        "surrogate-in-a-value",
        "low-surrogate",
        "surrogate-in-a-key",
        "surrogate-pair",
        "escaped-backslash",
        "numbers-json-has-no-form-for",
        "big-integer",
    ],
)
def test_what_json_cannot_carry_is_replaced_in_its_place_alone(
    harness: Harness, extra: str, sent: Any
) -> None:
    harness.endpoint.queue(_with(extra))
    assert harness.poll() == (1, POLL_INTERVAL_SECONDS)
    reading = harness.poller.reading
    assert (reading.stale, reading.windows) == (False, [FIVE_HOUR, SEVEN_DAY])
    wire = json.loads(reading.model_dump_json(by_alias=True))
    assert wire["answer"] == {**ENDPOINT_BODY, "extra": sent}


@pytest.mark.parametrize("held", [None, ENDPOINT_BODY], ids=["nothing-held", "an-answer-held"])
@pytest.mark.parametrize("kind", ["objects", "arrays"])
def test_an_answer_that_cannot_be_sent_leaves_the_one_held_beside_fresh_figures(
    harness: Harness, caplog: pytest.LogCaptureFixture, kind: str, held: dict[str, Any] | None
) -> None:
    if held is not None:
        harness.poll()
    harness.clock.advance(POLL_INTERVAL_SECONDS)
    harness.endpoint.queue(_with(_nested(300, kind)))
    assert harness.poll() == (1, POLL_INTERVAL_SECONDS)
    assert harness.poller.reading == UsageReading(
        taken_at=harness.clock.at.replace(microsecond=0),
        stale=False,
        stale_reason=None,
        windows=[FIVE_HOUR, SEVEN_DAY],
        answer=held,
    )
    assert "a body this cannot send on: PydanticSerializationError" in caplog.text
    harness.endpoint.queue(_with('"the next one"'))
    harness.poll()
    assert harness.poller.reading.answer == {**ENDPOINT_BODY, "extra": "the next one"}


def test_an_answer_neither_readable_nor_sendable_is_an_endpoint_error(harness: Harness) -> None:
    harness.poll()
    harness.endpoint.queue(httpx.Response(200, content=_nested(300, "objects").encode()))
    assert harness.poll() == (1, 2 * POLL_INTERVAL_SECONDS)
    reading = harness.poller.reading
    assert reading.stale_reason == UsageStaleReason.endpoint_error
    assert (reading.windows, reading.answer) == ([FIVE_HOUR, SEVEN_DAY], ENDPOINT_BODY)


def test_no_log_line_carries_the_answer(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    marker = "only-in-the-answer"
    unreadable = {**ENDPOINT_BODY, "five_hour": {"utilization": "8"}, "extra": marker}
    harness.endpoint.queue(
        _with(f'"{marker}"'),
        _with(rf'"{marker} \ud800"'),
        _with(f'{{"{marker}": {_nested(300, "objects")}}}'),
        httpx.Response(200, json=unreadable),
        httpx.Response(200, json=[marker]),
        httpx.Response(200, content=f'{{"{marker}"'.encode()),
        httpx.Response(500, json={"error": marker}),
    )
    for _ in range(7):
        harness.poll()
    assert "five_hour.utilization: '8'" in caplog.text
    assert marker not in caplog.text


# --- failures keep the last windows and back off ----------------------------------------------


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (_answer(401), UsageStaleReason.token_rejected),
        (_answer(403), UsageStaleReason.token_rejected),
        (_answer(429), UsageStaleReason.rate_limited),
        (_answer(500), UsageStaleReason.endpoint_error),
        (_answer(404), UsageStaleReason.endpoint_error),
        (httpx.ConnectError("unreachable"), UsageStaleReason.endpoint_error),
        (httpx.ReadTimeout("timed out"), UsageStaleReason.endpoint_error),
    ],
    ids=["401", "403", "429", "500", "404", "unreachable", "timeout"],
)
def test_a_failed_call_keeps_the_last_reading_and_marks_it_stale(
    harness: Harness, answer: httpx.Response | Exception, reason: UsageStaleReason
) -> None:
    # V08: the last reading is kept with its own takenAt and answer, marked stale with the reason.
    # An error's own body is no answer.
    harness.poll()
    taken_at = harness.poller.reading.taken_at
    harness.endpoint.queue(answer)
    harness.clock.advance(POLL_INTERVAL_SECONDS)
    published, delay = harness.poll()
    assert harness.poller.reading == UsageReading(
        taken_at=taken_at,
        stale=True,
        stale_reason=reason,
        windows=[FIVE_HOUR, SEVEN_DAY],
        answer=ENDPOINT_BODY,
    )
    assert (published, delay) == (1, 2 * POLL_INTERVAL_SECONDS)


def test_a_failure_with_no_reading_yet_keeps_none(harness: Harness) -> None:
    harness.endpoint.queue(_answer(500))
    harness.poll()
    assert _wire(harness.poller.reading) == {
        "takenAt": None,
        "stale": True,
        "staleReason": "endpoint-error",
        "windows": [],
        "answer": None,
    }


def test_the_backoff_doubles_to_an_hour_and_an_answer_brings_it_back(harness: Harness) -> None:
    harness.endpoint.queue(*(_answer(500) for _ in range(4)))
    delays = [harness.poll()[1] for _ in range(4)]
    assert delays == [1200.0, 2400.0, MAX_BACKOFF_SECONDS, MAX_BACKOFF_SECONDS]
    assert harness.poll() == (1, POLL_INTERVAL_SECONDS)
    assert not harness.poller.reading.stale
    harness.endpoint.queue(_answer(500))
    assert harness.poll()[1] == 2 * POLL_INTERVAL_SECONDS


def test_the_backoff_stays_an_hour_however_long_the_calls_fail(harness: Harness) -> None:
    async def fail(times: int) -> list[float]:
        return [await harness.poller.poll_once() for _ in range(times)]

    harness.endpoint.queue(*(_answer(500) for _ in range(1100)))
    assert set(asyncio.run(fail(1100))[2:]) == {MAX_BACKOFF_SECONDS}
    harness.endpoint.queue(_answer(403))
    assert harness.poll()[1] == MAX_BACKOFF_SECONDS
    assert harness.poller.reading.stale_reason == UsageStaleReason.token_rejected


def test_a_longer_retry_after_is_waited_out(harness: Harness) -> None:
    harness.endpoint.queue(_answer(429, {"Retry-After": "7200"}))
    _published, delay = harness.poll()
    assert harness.poller.reading.stale_reason == UsageStaleReason.rate_limited
    assert delay == 7200.0


def test_a_shorter_retry_after_does_not_shorten_the_backoff(harness: Harness) -> None:
    harness.endpoint.queue(_answer(429, {"Retry-After": "30"}))
    assert harness.poll()[1] == 2 * POLL_INTERVAL_SECONDS


def test_a_retry_after_given_as_a_date_is_waited_out(harness: Harness) -> None:
    at = START.replace(microsecond=0) + timedelta(hours=3)
    harness.endpoint.queue(_answer(429, {"Retry-After": at.strftime("%a, %d %b %Y %H:%M:%S GMT")}))
    assert harness.poll()[1] == pytest.approx(3 * 3600 - 0.52489, abs=1e-3)


def test_an_unreadable_retry_after_leaves_the_backoff(harness: Harness) -> None:
    harness.endpoint.queue(_answer(429, {"Retry-After": "soon"}))
    assert harness.poll()[1] == 2 * POLL_INTERVAL_SECONDS


# --- the credential --------------------------------------------------------------------------


def test_past_its_expiry_the_poll_makes_no_call_and_keeps_the_cadence(harness: Harness) -> None:
    # V05: past `expiresAt` the poll skips the call and the reading is stale, token-expired; a skip
    # is no failure, so neither its own delay nor the next call's backoff grows.
    harness.poll()
    harness.clock.advance(9 * 3600)
    published, delay = harness.poll()
    assert len(harness.endpoint.requests) == 1
    reading = harness.poller.reading
    assert (reading.stale, reading.stale_reason) == (True, UsageStaleReason.token_expired)
    assert (reading.windows, reading.answer) == ([FIVE_HOUR, SEVEN_DAY], ENDPOINT_BODY)
    assert (published, delay) == (1, POLL_INTERVAL_SECONDS)
    assert harness.poll() == (1, POLL_INTERVAL_SECONDS)
    _credentials(harness.path.parent.parent, expires_at=harness.clock.at + timedelta(hours=8))
    harness.endpoint.queue(_answer(500))
    assert harness.poll()[1] == 2 * POLL_INTERVAL_SECONDS


def test_the_file_is_read_afresh_on_every_poll(harness: Harness) -> None:
    # A token a running `claude` refreshed is picked up by the next poll.
    harness.poll()
    _credentials(harness.path.parent.parent, token="sk-ant-oat01-rotated")
    harness.poll()
    assert [r.headers["Authorization"] for r in harness.endpoint.requests] == [
        f"Bearer {ACCESS_TOKEN}",
        "Bearer sk-ant-oat01-rotated",
    ]


@pytest.mark.parametrize(
    "content",
    [
        None,
        b"{ not json",
        b"\xff\xfe",
        b"[]",
        b'{"claudeAiOauth": null}',
        b'{"claudeAiOauth": {"expiresAt": 1893456000000}}',
        b'{"claudeAiOauth": {"accessToken": "", "expiresAt": 1893456000000}}',
        b'{"claudeAiOauth": {"accessToken": "t"}}',
        b'{"claudeAiOauth": {"accessToken": "t", "expiresAt": "1893456000000"}}',
        b'{"claudeAiOauth": {"accessToken": "t", "expiresAt": true}}',
        b'{"claudeAiOauth": {"accessToken": "t", "expiresAt": 1e300}}',
    ],
    ids=[
        "missing",
        "not-json",
        "not-utf8",
        "not-an-object",
        "no-oauth-block",
        "no-access-token",
        "empty-access-token",
        "no-expiry",
        "expiry-a-string",
        "expiry-a-bool",
        "expiry-out-of-range",
    ],
)
def test_no_usable_credential_gives_a_reading_that_says_so(
    harness: Harness, content: bytes | None
) -> None:
    # V08: no call, the no-credential reason, and the 10-minute cadence.
    if content is None:
        harness.path.unlink()
    else:
        harness.path.write_bytes(content)
    published, delay = harness.poll()
    assert harness.endpoint.requests == []
    assert _wire(harness.poller.reading) == {
        "takenAt": None,
        "stale": True,
        "staleReason": "no-credential",
        "windows": [],
        "answer": None,
    }
    assert (published, delay) == (1, POLL_INTERVAL_SECONDS)


def test_an_unreadable_credential_file_gives_no_credential(harness: Harness) -> None:
    harness.path.unlink()
    harness.path.mkdir()
    assert read_access_token(harness.path) is None


def test_the_poll_never_writes_the_file_and_calls_nothing_but_the_endpoint(
    harness: Harness,
) -> None:
    # V05: no refresh — the only URL ever called is the usage endpoint, whatever it answers, and
    # the credential file is byte-for-byte and stamp-for-stamp what it was.
    before = (harness.path.read_bytes(), harness.path.stat().st_mtime_ns)
    harness.endpoint.queue(_answer(401), _answer(403), _answer(429), _answer(500))
    for _ in range(6):
        harness.poll()
    harness.clock.advance(9 * 3600)
    harness.poll()
    assert {str(r.url) for r in harness.endpoint.requests} == {USAGE_URL}
    assert (harness.path.read_bytes(), harness.path.stat().st_mtime_ns) == before


def test_nothing_of_the_credential_reaches_a_log_line_or_the_reading(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    # V09: every path — success, 401/403, 429, an unreachable endpoint, an unreadable body, an
    # expired token, an unreadable file.
    caplog.set_level(logging.DEBUG)
    harness.endpoint.queue(
        httpx.Response(200, json=ENDPOINT_BODY),
        _answer(401),
        _answer(403),
        _answer(429, {"Retry-After": "60"}),
        httpx.ConnectError(f"unreachable Bearer {ACCESS_TOKEN}"),
        httpx.Response(200, content=b"<html>"),
    )
    seen: list[str] = []
    for _ in range(6):
        harness.poll()
        seen.append(harness.poller.reading.model_dump_json(by_alias=True))
    harness.clock.advance(9 * 3600)
    harness.poll()
    seen.append(harness.poller.reading.model_dump_json(by_alias=True))
    harness.path.write_bytes(b'{"claudeAiOauth": {"accessToken": "' + ACCESS_TOKEN.encode())
    harness.poll()
    seen.append(harness.poller.reading.model_dump_json(by_alias=True))
    assert caplog.records
    for secret in (ACCESS_TOKEN, REFRESH_TOKEN):
        assert secret not in caplog.text
        assert all(secret not in text for text in seen)
    assert ACCESS_TOKEN not in repr(read_access_token(_credentials(harness.path.parent.parent)))


# --- every poll publishes its reading ---------------------------------------------------------


def test_a_poll_that_only_moves_taken_at_publishes_its_reading(harness: Harness) -> None:
    assert harness.poll()[0] == 1
    first = harness.poller.reading
    harness.clock.advance(POLL_INTERVAL_SECONDS)
    assert harness.poll() == (1, POLL_INTERVAL_SECONDS)
    moved = START.replace(microsecond=0) + timedelta(seconds=POLL_INTERVAL_SECONDS)
    assert harness.published == [first, first.model_copy(update={"taken_at": moved})]


def test_a_sub_second_move_of_a_reset_time_publishes_the_same_figures(harness: Harness) -> None:
    harness.poll()
    body = copy.deepcopy(ENDPOINT_BODY)
    body["five_hour"]["resets_at"] = "2026-10-26T21:00:00.981234+00:00"
    harness.endpoint.queue(httpx.Response(200, json=body))
    assert harness.poll()[0] == 1
    assert harness.published[-1].windows == [FIVE_HOUR, SEVEN_DAY]
    assert harness.published[-1].answer == body


@pytest.mark.parametrize(
    "mutate",
    [
        lambda body: body["five_hour"].update(utilization=9.0),
        lambda body: body["seven_day"].update(resets_at="2026-11-05T10:00:00.1+00:00"),
        lambda body: body.update(five_hour=None),
    ],
    ids=["share", "reset-time", "window-leaves"],
)
def test_a_moved_figure_is_published(
    harness: Harness, mutate: Callable[[dict[str, Any]], Any]
) -> None:
    harness.poll()
    body = copy.deepcopy(ENDPOINT_BODY)
    mutate(body)
    harness.endpoint.queue(httpx.Response(200, json=body))
    assert harness.poll()[0] == 1
    before, after = harness.published
    assert before.windows != after.windows


def test_every_poll_publishes_whatever_its_outcome_and_the_one_before(harness: Harness) -> None:
    harness.poll()
    harness.endpoint.queue(_answer(500), _answer(500), _answer(429))
    for _ in range(4):
        assert harness.poll()[0] == 1
    harness.path.unlink()
    for _ in range(2):
        assert harness.poll()[0] == 1
    assert [reading.stale_reason for reading in harness.published] == [
        None,
        UsageStaleReason.endpoint_error,
        UsageStaleReason.endpoint_error,
        UsageStaleReason.rate_limited,
        None,
        UsageStaleReason.no_credential,
        UsageStaleReason.no_credential,
    ]


def test_a_reading_is_published_once_the_poll_holds_it(tmp_path: Path) -> None:
    # V03: the reading handed to the stream is the one `GET /usage` answers from that moment — held
    # before the publish, which is what a subscriber seeded from the held reading relies on.
    endpoint = Endpoint()
    endpoint.queue(httpx.Response(200, json=ENDPOINT_BODY), _answer(429))
    seen: list[tuple[UsageReading, UsageReading]] = []
    poller = UsagePoller(
        _credentials(tmp_path),
        httpx.AsyncClient(transport=httpx.MockTransport(endpoint.handle)),
        publish=lambda reading: seen.append((reading, poller.reading)),
        clock=Clock(),
    )

    async def twice() -> None:
        await poller.poll_once()
        await poller.poll_once()

    asyncio.run(twice())
    assert [published.stale_reason for published, _ in seen] == [
        None,
        UsageStaleReason.rate_limited,
    ]
    assert all(published is held for published, held in seen)


# --- the loop ---------------------------------------------------------------------------------


def test_the_loop_polls_at_once_then_sleeps_each_poll_s_delay(tmp_path: Path) -> None:
    # V06: the first poll runs at start, before any sleep; then one poll per delay.
    clock = Clock()
    endpoint = Endpoint()
    endpoint.queue(httpx.Response(200, json=ENDPOINT_BODY), _answer(500))
    slept: list[tuple[float, int]] = []
    done = asyncio.Event()

    async def sleep(seconds: float) -> None:
        slept.append((seconds, len(endpoint.requests)))
        clock.advance(seconds)
        if len(slept) == 3:
            done.set()
            await asyncio.Event().wait()

    async def run() -> None:
        poller = UsagePoller(
            _credentials(tmp_path),
            httpx.AsyncClient(transport=httpx.MockTransport(endpoint.handle)),
            publish=lambda _reading: None,
            clock=clock,
            sleep=sleep,
        )
        poller.start()
        await asyncio.wait_for(done.wait(), timeout=5)
        await poller.stop()

    asyncio.run(run())
    assert slept == [(POLL_INTERVAL_SECONDS, 1), (2 * POLL_INTERVAL_SECONDS, 2), (600.0, 3)]


def test_a_poll_that_raises_does_not_end_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    done = asyncio.Event()

    async def explode(self: UsagePoller) -> None:
        calls.append(1)
        if len(calls) == 2:
            done.set()
        raise RuntimeError("boom")

    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(UsagePoller, "poll_once", explode)

    async def run() -> None:
        poller = UsagePoller(
            tmp_path / "absent",
            httpx.AsyncClient(transport=httpx.MockTransport(Endpoint().handle)),
            publish=lambda _reading: None,
            sleep=sleep,
        )
        poller.start()
        await asyncio.wait_for(done.wait(), timeout=5)
        await poller.stop()

    asyncio.run(run())
    assert slept[0] == POLL_INTERVAL_SECONDS
