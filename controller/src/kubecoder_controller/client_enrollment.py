"""The pending client-enrollment requests (slice 187) — the bootstrap half of the credential
lifecycle.

A machine that holds **no** credential cannot call a guarded route to ask for one, so it posts an
unauthenticated request naming itself; the controller parks it here and hands back a request id
plus a short verification code the machine displays. The operator sees the request in Telegram,
compares the code against the screen in front of them, and approves — and only that approval mints
(R4). Nothing in this module mints on its own.

**Process state, not share state.** A parked request lives for minutes and a controller restart
legitimately loses them: a client polling across one learns ``gone`` and asks again, which is the
recoverable path R7 requires. Only the *minted record* is durable — that is
:mod:`~kubecoder_controller.client_credentials`, on the share.

**Bounded both ways.** A TTL, so a request nobody answers stops being answerable; and a cap that
refuses the **new** request rather than evicting one the operator may be mid-approval on, so an
unauthenticated route cannot grow controller memory without bound.
"""

from __future__ import annotations

import secrets
import string
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from kubecoder_contracts import EnrollmentState

from .client_credentials import IssuedCredential

# How long a parked request stays answerable. Long enough for the operator to pick up a phone,
# short enough that an unattended prompt does not stay live.
ENROLLMENT_TTL_SECONDS = 300.0

# How many requests may be parked at once, answered ones included: an approved request holds its
# slot until it is collected, a denied one until its TTL runs out. Expired requests do not count —
# every entry point prunes before it counts. Reaching the cap refuses the newest arrival; nothing
# already parked is displaced.
ENROLLMENT_CAPACITY = 16

# Bytes fed to ``secrets.token_urlsafe`` for a request id, which renders them as 22 characters.
# Two bounds meet here. The id is the ONLY secret protecting an unauthenticated one-time credential
# handoff, so it is random rather than derived from anything (a counter, a timestamp or the name
# would all be guessable). And the bot addresses its approve/deny buttons by it, inside Telegram's
# 64-byte ``callback_data`` cap (``bot/src/kubecoder_bot/render.py``, which raises rather than
# emitting an unrenderable button): ``<verb>:<id>`` at this width is ~26 bytes.
REQUEST_ID_ENTROPY_BYTES = 16

# The code the asking machine displays and the operator compares in the prompt. It is read aloud
# off one screen and matched on another, so it is short and digits-only; it is not a secret and
# guards nothing on its own — the approval it rides is already operator-guarded.
VERIFICATION_CODE_DIGITS = 6


class EnrollmentCapacityReached(RuntimeError):
    """The pending set is full, so this request is refused. Nothing parked is evicted."""


@dataclass(frozen=True)
class EnrollmentRequest:
    """A parked request as everything outside this module sees one. It never carries the credential:
    the one read that returns one is the collecting poll, which burns the request as it answers."""

    request_id: str
    name: str
    verification_code: str
    # Whether the store already holds a record under this name — the operator's prompt says so,
    # because approving drops that credential. Never answered to the unauthenticated caller.
    replaces_existing: bool


@dataclass(frozen=True)
class EnrollmentOutcome:
    """What a poll gets back. ``credential`` is set on exactly one read of one request, ever."""

    state: EnrollmentState
    name: str | None = None
    credential: str | None = None


@dataclass
class _Parked:
    request: EnrollmentRequest
    deadline: float
    state: EnrollmentState
    credential: str | None = None


class PendingEnrollments:
    """The parked requests, keyed by request id.

    Every entry point takes the lock and prunes first, so an expired request is never answerable
    however it is reached — polled, approved or denied.
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = ENROLLMENT_TTL_SECONDS,
        capacity: int = ENROLLMENT_CAPACITY,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl_seconds
        self._capacity = capacity
        # Monotonic, not wall clock: a request's window must not stretch or collapse when the host
        # steps its clock.
        self._clock = clock
        self._lock = threading.Lock()
        self._parked: dict[str, _Parked] = {}

    def park(self, name: str, *, replaces_existing: bool) -> EnrollmentRequest:
        """Park a request for ``name`` and return what the asking machine holds while it waits.
        Raises :class:`EnrollmentCapacityReached` when the set is full."""
        request = EnrollmentRequest(
            request_id=secrets.token_urlsafe(REQUEST_ID_ENTROPY_BYTES),
            name=name,
            verification_code="".join(
                secrets.choice(string.digits) for _ in range(VERIFICATION_CODE_DIGITS)
            ),
            replaces_existing=replaces_existing,
        )
        with self._lock:
            self._prune()
            if len(self._parked) >= self._capacity:
                raise EnrollmentCapacityReached(
                    f"the controller holds {self._capacity} pending enrollment requests; "
                    "answer one or wait for it to expire"
                )
            self._parked[request.request_id] = _Parked(
                request=request,
                deadline=self._clock() + self._ttl,
                state=EnrollmentState.pending,
            )
        return request

    def approve(
        self, request_id: str, issue: Callable[[str], IssuedCredential]
    ) -> EnrollmentRequest | None:
        """Mint through ``issue`` and hold the credential for the asking machine's next poll.
        ``None`` when the request is not pending — expired, already answered, or never held.

        ``issue`` runs under the lock, which is what makes one approval mint once: a second call
        for the same id finds the request no longer pending rather than racing to mint beside it.
        """
        with self._lock:
            self._prune()
            parked = self._parked.get(request_id)
            if parked is None or parked.state is not EnrollmentState.pending:
                return None
            parked.credential = issue(parked.request.name).credential
            parked.state = EnrollmentState.approved
            return parked.request

    def deny(self, request_id: str) -> EnrollmentRequest | None:
        """Refuse the request, keeping it until its TTL so the asking machine learns ``denied``
        rather than ``gone`` — a denial is recoverable by asking again, and the client can only act
        on that if it is told. ``None`` when the request is not pending."""
        with self._lock:
            self._prune()
            parked = self._parked.get(request_id)
            if parked is None or parked.state is not EnrollmentState.pending:
                return None
            parked.state = EnrollmentState.denied
            return parked.request

    def pending(self) -> tuple[EnrollmentRequest, ...]:
        """Every request still waiting for an answer, the expired pruned off first.

        A subscriber attaching to the fleet stream is handed this set, so a bot that reconnects
        inside a request's window can still answer it rather than leaving the operator with no
        prompt (V17). An approved or denied request is not in it: what is already settled is not
        announced again.
        """
        with self._lock:
            self._prune()
            return tuple(
                parked.request
                for parked in self._parked.values()
                if parked.state is EnrollmentState.pending
            )

    def collect(self, request_id: str) -> EnrollmentOutcome:
        """The poll. An approved request answers with its credential and is burnt in the same
        breath, so a second poll — and every other read of every other surface — answers ``gone``
        (D224). Unknown, expired and already-collected are that one answer too: an id that never
        existed must not be distinguishable from one that has been spent."""
        with self._lock:
            self._prune()
            parked = self._parked.get(request_id)
            if parked is None:
                return EnrollmentOutcome(state=EnrollmentState.gone)
            if parked.state is EnrollmentState.approved:
                del self._parked[request_id]
                return EnrollmentOutcome(
                    state=EnrollmentState.approved,
                    name=parked.request.name,
                    credential=parked.credential,
                )
            return EnrollmentOutcome(state=parked.state, name=parked.request.name)

    def _prune(self) -> None:
        """Drop everything past its deadline. Call with the lock held."""
        now = self._clock()
        for request_id in [
            request_id for request_id, parked in self._parked.items() if parked.deadline <= now
        ]:
            del self._parked[request_id]
