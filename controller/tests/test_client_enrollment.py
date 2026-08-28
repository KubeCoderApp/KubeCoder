"""The parked enrollment requests (187, R4): the TTL, the cap, the single-use poll, the four
outcomes a client tells apart, and the snapshot a connecting stream subscriber is seeded from. The
routes over this store live in ``test_api.py``."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from kubecoder_contracts import EnrollmentState
from kubecoder_controller.client_credentials import IssuedCredential
from kubecoder_controller.client_enrollment import (
    ENROLLMENT_TTL_SECONDS,
    EnrollmentCapacityReached,
    PendingEnrollments,
)

# The bot's cap on a whole `<verb>:<arg>` callback_data string, restated here because the bot is a
# separate package this suite does not import (bot/src/kubecoder_bot/render.py, which raises rather
# than emitting an unrenderable button).
CALLBACK_DATA_MAX = 64


class _Clock:
    """A hand-wound monotonic clock, so a TTL is exercised without sleeping."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _issuer() -> tuple[Callable[[str], IssuedCredential], list[str]]:
    """A stand-in for the credential store's ``issue``, recording every name it minted for."""
    minted: list[str] = []

    def issue(name: str) -> IssuedCredential:
        minted.append(name)
        return IssuedCredential(name=name, credential=f"credential-{len(minted)}", replaced=False)

    return issue, minted


def test_a_parked_request_is_pending_until_it_is_answered() -> None:
    pending = PendingEnrollments()

    request = pending.park("laptop", replaces_existing=False)

    assert request.name == "laptop"
    assert request.verification_code.isdigit()
    outcome = pending.collect(request.request_id)
    assert outcome.state is EnrollmentState.pending
    assert outcome.name == "laptop"
    assert outcome.credential is None
    # A poll of a pending request is not a burn — the client polls until it is answered.
    assert pending.collect(request.request_id).state is EnrollmentState.pending


def test_an_unknown_request_id_is_gone() -> None:
    # V16: unknown, expired and already-collected are ONE answer, so an id that never existed is
    # indistinguishable from one that has been spent.
    assert PendingEnrollments().collect("never-held").state is EnrollmentState.gone


def test_the_request_id_is_unguessable_and_fits_a_telegram_button() -> None:
    # V15: the id is the only secret protecting an unauthenticated one-time credential handoff, and
    # it is also what the bot's approve/deny buttons are addressed by. Both bounds at once.
    pending = PendingEnrollments(capacity=64)

    ids = {pending.park("laptop", replaces_existing=False).request_id for _ in range(64)}

    assert len(ids) == 64  # random, not a counter and not derived from the name
    for request_id in ids:
        assert "laptop" not in request_id
        assert len(request_id) >= 22  # ~128 bits, url-safe base64
        assert len(f"approve:{request_id}".encode()) <= CALLBACK_DATA_MAX


def test_approval_mints_once_and_the_poll_hands_the_credential_over_exactly_once() -> None:
    # V12: the collecting poll burns the request, so the credential is on the wire once and every
    # later poll answers `gone`.
    pending = PendingEnrollments()
    issue, minted = _issuer()
    request = pending.park("laptop", replaces_existing=False)

    assert pending.approve(request.request_id, issue) == request

    collected = pending.collect(request.request_id)
    assert collected.state is EnrollmentState.approved
    assert collected.name == "laptop" and collected.credential == "credential-1"
    assert pending.collect(request.request_id).state is EnrollmentState.gone
    assert minted == ["laptop"]


def test_a_second_approval_mints_nothing() -> None:
    # The prompt is a broadcast, so two operators (or one operator twice) can answer it. The second
    # approval finds the request no longer pending rather than minting a second credential and
    # stranding the first.
    pending = PendingEnrollments()
    issue, minted = _issuer()
    request = pending.park("laptop", replaces_existing=False)
    pending.approve(request.request_id, issue)

    assert pending.approve(request.request_id, issue) is None
    assert pending.deny(request.request_id) is None
    assert minted == ["laptop"]


def test_a_denied_request_is_told_apart_from_a_gone_one() -> None:
    # V16: a denial is recoverable by asking again, and the client can only act on that if the poll
    # says `denied` rather than `gone`. It stays that way until the TTL takes it.
    clock = _Clock()
    pending = PendingEnrollments(clock=clock)
    issue, minted = _issuer()
    request = pending.park("laptop", replaces_existing=False)

    assert pending.deny(request.request_id) == request

    assert pending.collect(request.request_id).state is EnrollmentState.denied
    assert pending.approve(request.request_id, issue) is None
    clock.advance(ENROLLMENT_TTL_SECONDS)
    assert pending.collect(request.request_id).state is EnrollmentState.gone
    assert minted == []


def test_a_request_nobody_answers_stops_being_answerable() -> None:
    # V13: the TTL, on every entry point — an expired request cannot be polled, approved or denied,
    # so an unattended prompt approved an hour later mints nothing.
    clock = _Clock()
    pending = PendingEnrollments(clock=clock)
    issue, minted = _issuer()
    request = pending.park("laptop", replaces_existing=False)

    clock.advance(ENROLLMENT_TTL_SECONDS + 1)

    assert pending.collect(request.request_id).state is EnrollmentState.gone
    assert pending.approve(request.request_id, issue) is None
    assert pending.deny(request.request_id) is None
    assert minted == []


def test_the_cap_refuses_the_new_request_rather_than_evicting_one() -> None:
    # V13: the pending set is bounded because an unauthenticated route feeds it, and reaching the
    # bound must not displace a request the operator may be mid-approval on.
    clock = _Clock()
    pending = PendingEnrollments(capacity=2, clock=clock)
    issue, minted = _issuer()
    first = pending.park("laptop", replaces_existing=False)
    second = pending.park("desktop", replaces_existing=False)

    with pytest.raises(EnrollmentCapacityReached):
        pending.park("phone", replaces_existing=False)

    assert pending.collect(first.request_id).state is EnrollmentState.pending
    assert pending.approve(second.request_id, issue) == second
    assert minted == ["desktop"]
    # And the bound is not permanent: the TTL clears the set, so room returns without a restart.
    clock.advance(ENROLLMENT_TTL_SECONDS + 1)
    assert pending.park("phone", replaces_existing=False).name == "phone"


def test_the_pending_snapshot_holds_exactly_what_is_still_answerable() -> None:
    # The fleet stream's connect seed reads this, so what it returns IS what a reconnecting bot is
    # asked to answer: an approved, denied or expired request is settled and must not raise a
    # second prompt, while a request nobody has touched must survive being read.
    clock = _Clock()
    pending = PendingEnrollments(clock=clock)
    issue, _minted = _issuer()
    approved = pending.park("approved-one", replaces_existing=False)
    denied = pending.park("denied-one", replaces_existing=True)
    waiting = pending.park("waiting-one", replaces_existing=False)
    pending.approve(approved.request_id, issue)
    pending.deny(denied.request_id)

    assert pending.pending() == (waiting,)
    # Reading it settles nothing: the snapshot is not a poll, so the request stays answerable.
    assert pending.pending() == (waiting,)
    assert pending.collect(waiting.request_id).state is EnrollmentState.pending

    clock.advance(ENROLLMENT_TTL_SECONDS + 1)
    assert pending.pending() == ()
